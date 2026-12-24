import { type FilePosition, FileViewerContext, type OpenFileOptions } from "./FileViewerContext";
import {
  BotIcon,
  CheckIcon,
  ChevronDownIcon,
  FileIcon,
  GlobeIcon,
  Loader2Icon,
  MaximizeIcon,
  MessagesSquareIcon,
  MinimizeIcon,
  MonitorPlayIcon,
  PencilIcon,
  PlusIcon,
  TerminalIcon,
  XIcon,
} from "lucide-react";
import { toast } from "sonner";
import {
  type ComponentType,
  type CSSProperties,
  type ReactElement,
  type ReactNode,
  type Ref,
  type RefObject,
  lazy,
  memo,
  Suspense,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { cn } from "@/lib/utils";
import { type SessionTool, SessionToolStrip } from "@/shell/SessionToolStrip";
import { WorkspacePanelHeaderContext, WorkspacePanelHeaderSlot } from "./WorkspacePanelHeader";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import {
  CompactShortcutKeys,
  ESC_KEY,
  NEW_BROWSER_TAB_KEYS,
  NEW_TERMINAL_KEYS,
  workspaceTabAriaShortcut,
  workspaceTabShortcutKeys,
} from "@/components/KeyboardShortcut";
import { useDesktopCommand } from "@/lib/desktopCommands";
import { hasCommandModifier } from "@/lib/hotkeys";
import { shortcutAriaKeys, shortcutKeys } from "@/lib/shortcuts/registry";
import { focusedBrowserView, supportsDesktopCommands } from "@/lib/nativeBridge";
import {
  type DefaultWorkspaceTab,
  defaultWorkspaceTabs,
  readDefaultWorkspaceTab,
  readPinnedWorkspaceTabs,
} from "@/lib/workspaceTabPreferences";
import { isEditorLevel, isOwnerLevel } from "@/lib/permissionsApi";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSeparator,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { BrowserPane } from "@/components/BrowserPane/BrowserPane";
import { ChromeBrowserPane } from "@/components/ChromeBrowserPane/ChromeBrowserPane";
import {
  CHROME_BROWSER_LABEL,
  type ChromeNewTabResult,
  useChromeBrowserTab,
} from "@/components/ChromeBrowserPane/useChromeBrowserTab";
import { navigableStartUrl } from "@/components/ChromeBrowserPane/chromeBrowserProtocol";
import { useChromeBrowserDrawing } from "@/components/ChromeBrowserPane/chromeBrowserDrawing";
import { browserPageLabel } from "@/lib/browserPageLabel";
import {
  effectiveDefaultBrowser,
  queueChromeBrowserLink,
  registerChromeBrowserLinkHandler,
} from "@/lib/chromeBrowserLinks";
import { browserViewId, useBrowserTabs } from "@/hooks/useBrowserTabs";
import { useInertRef } from "@/hooks/useInertRef";
import { type MenuCloseHandOff, useMenuCloseHandOff } from "@/hooks/useMenuCloseHandOff";
import { WorkspaceMaskPlaceholder, useMaskFocusPark } from "./WorkspaceMaskPlaceholder";
import { requestSandboxWake } from "@/hooks/useSandboxAutoWake";
import { useWorkspaceTabHotkeys } from "@/hooks/useWorkspaceTabHotkeys";
import { useSideChats } from "@/hooks/useSideChats";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { skipToken, useQuery } from "@tanstack/react-query";
import { fetchSideChats, sideChatsQueryKey } from "@/lib/sideChatAnchors";
import { MobilePanelDrawer } from "./MobilePanelDrawer";
import { InlineRenameInput } from "./InlineRenameInput";
import { WorkspaceRailEdgeHandle } from "./WorkspaceRailResizeHandle";
import { SUBAGENT_TAB_FALLBACK_LABEL, SubagentTabPane, useSubagentTabLabels } from "./SubagentTab";
import { type SubagentPanelOpener, SubagentPanelOpenerContext } from "./subagentPanelOpener";
import { SideChatPane } from "@/components/chat/SideChatPane";
import { useChatStore } from "@/store/chatStore";
import { useCanStartSideChat, useIsSessionOwner } from "@/hooks/usePermissions";
import { supportsSideChat } from "@/lib/sideChat";
import { startSideChat, stopSideChat } from "./sideChatLifecycle";
import { subagentSessionIdFromTab } from "@/lib/subagentTabs";
import { USER_SESSION_TITLE_MAX_CHARS } from "@/lib/sessionTitles";
import { type Agent, useSessionAgent } from "@/hooks/useAgents";
import type { SessionLiveness } from "@/hooks/useSessionLiveness";
import {
  findAgentTerminal,
  isAgentTerminalKey,
  terminalDisplayLabel,
  terminalTabKey,
  useCreateTerminal,
  useTerminals,
  type TerminalInfo,
} from "@/hooks/useTerminals";
import { SuppressBrowserView } from "@/hooks/useSuppressBrowserView";
import { readPreferredShell, resolveDefaultShell, writePreferredShell } from "./preferredShell";
import {
  scrollTabIntoView,
  useCompactWorkspaceTabs,
  WorkspaceTabsScroller,
} from "./WorkspaceTabsScroller";
import { FilesPanel } from "./FilesPanel";
import { resolveWorkspaceActiveView } from "./workspaceActiveView";
import { ContentSearchPanel } from "./ContentSearchPanel";
import { FileViewer } from "./FileViewer";
import { ResponsiveViewerSlot } from "./ResponsiveViewerSlot";
import { TasksPanel } from "./TasksPanel";
import { SessionDescendantRuns } from "@/components/workflows/WorkflowRunRow";
import { PullRequestPanel } from "./PullRequestPanel";
import type { ChangedSort } from "./FlatFileList";
import { SubagentsPanel } from "./SubagentsPanel";
import { useTerminalStatuses } from "./useTerminalStatuses";
import { useTerminalFirst } from "./TerminalFirstContext";
import type { RightRailTab } from "./railTabs";
import {
  WORKSPACE_PANEL_TABS,
  type WorkspacePanelTab,
  workspacePanelTabPresentation,
} from "./workspacePanelTabs";
import { Button } from "../components/ui/button";
import {
  SpaceFullScreenSlot,
  SpaceMobileDrawer,
  type SpaceRailNewItem,
  SpaceRailTabStrip,
  useSpaceRailTabState,
} from "@/spaces/ui/SpaceRailTabs";
import { SpaceOpenSessionButton } from "@/spaces/ui/SpaceOpenSessionButton";

const TerminalView = lazy(() =>
  import("@/components/blocks/TerminalView").then((m) => ({ default: m.TerminalView })),
);

function WorkspaceMenuShortcut({
  keys,
  className,
}: {
  keys: readonly string[];
  className?: string;
}) {
  return <CompactShortcutKeys keys={keys} className={className} />;
}

export function WorkspaceTabTooltip({
  label,
  shortcut,
  className,
  open,
  onOpenChange,
  children,
}: {
  label: string;
  shortcut?: string | readonly string[];
  className?: string;
  /** Controlled open state; omitted, the tooltip manages its own. */
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  children: ReactElement;
}) {
  return (
    <Tooltip open={open} onOpenChange={onOpenChange}>
      <TooltipTrigger asChild>
        <span className={cn("inline-flex shrink-0", className)}>{children}</span>
      </TooltipTrigger>
      <TooltipContent
        side="bottom"
        shortcut={typeof shortcut === "string" ? workspaceTabShortcutKeys(shortcut) : shortcut}
      >
        <span>{label}</span>
      </TooltipContent>
    </Tooltip>
  );
}

export const CLOSE_RIGHT_PANEL_LABEL = "Close right panel";

/** The panel's top-right X. It may hide when narrow; the header toggle beside Share also closes. */
export function WorkspacePanelCloseButton({
  onClose,
  className,
}: {
  onClose: () => void;
  className?: string;
}) {
  return (
    <WorkspaceTabTooltip label={CLOSE_RIGHT_PANEL_LABEL} shortcut={shortcutKeys("sidebar.right")}>
      <Button
        type="button"
        variant="ghost"
        aria-label={CLOSE_RIGHT_PANEL_LABEL}
        aria-keyshortcuts={shortcutAriaKeys("sidebar.right")}
        onClick={onClose}
        size="icon-xs"
        className={cn("flex size-6 text-muted-foreground hover:text-foreground", className)}
      >
        <XIcon className="size-4" />
      </Button>
    </WorkspaceTabTooltip>
  );
}

/** Outcome callbacks for a shell close, which first waits on the user's confirmation. */
export interface ShellCloseCallbacks {
  /** The user confirmed; the shells' kill requests are on their way. */
  onConfirmed?: () => void;
  /** The kill request for this shell's tab failed, so the tab stays. */
  onFailed?: (key: string) => void;
}

/** Close commands for an open tab; an absent command shows disabled. */
interface OpenTabCloseActions {
  close?: () => void;
  closeOthers?: () => void;
  closeAll?: () => void;
}

const NO_CLOSING_TERMINALS: readonly string[] = [];
/** Frames a content-search focus request keeps trying before it gives up. */
const SEARCH_FOCUS_FRAMES = 10;
/** User actions that cancel a pending content-search focus request. */
const SEARCH_FOCUS_ABANDON_EVENTS = ["pointerdown", "keydown", "focusin"] as const;

/** Whether *event* is the content-search shortcut, Cmd/Ctrl+Shift+F. */
function isContentSearchChord(event: globalThis.KeyboardEvent): boolean {
  return event.code === "KeyF" && hasCommandModifier(event) && event.shiftKey && !event.altKey;
}

const OPEN_TAB_ACTIVE_CLASS =
  "bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] text-foreground";
// Like browser tabs: labelled tabs shrink toward this floor, truncating their labels,
// before the strip falls back to icons only.
const OPEN_TAB_SIZE_CLASS = "min-w-16 shrink";
const COMPACT_OPEN_TAB_SIZE_CLASS = "shrink-0";
const OPEN_TAB_INACTIVE_CLASS =
  "text-muted-foreground hover:bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] hover:text-foreground";

/**
 * Inline editor for a tab's name; a blank name restores the default label. `onDone`
 * gets whether the edit ended from the keyboard (Enter or Escape).
 */
function SideChatNameInput({
  label,
  onRename,
  onDone,
  className,
}: {
  label: string;
  onRename: (name: string) => void;
  onDone: (fromKeyboard: boolean) => void;
  className?: string;
}) {
  // Rekeying can change the live label without changing the user's draft.
  const initialLabel = useRef(label).current;
  return (
    <InlineRenameInput
      initialValue={initialLabel}
      ariaLabel="Side chat name"
      maxLength={USER_SESSION_TITLE_MAX_CHARS}
      onCommit={(name, via) => {
        if (name.trim() !== initialLabel) onRename(name);
        onDone(via === "enter");
      }}
      onCancel={() => onDone(true)}
      className={cn(
        "min-w-0 rounded-sm bg-transparent px-1 text-foreground outline-none focus-visible:ring-1 focus-visible:ring-ring/60",
        className,
      )}
    />
  );
}

/**
 * Whether a tab's name is being edited. An edit ended with Enter or Escape puts focus
 * back on the tab, so tab shortcuts keep acting on the rail; a click away leaves it there.
 */
function useTabRename(onRenamingChange?: (renaming: boolean) => void) {
  const [renaming, setRenaming] = useState(false);
  const tabButtonRef = useRef<HTMLButtonElement>(null);
  const refocusTab = useRef(false);
  const renamingRef = useRef(false);
  const notifyRef = useRef(onRenamingChange);
  notifyRef.current = onRenamingChange;
  useEffect(
    () => () => {
      if (renamingRef.current) notifyRef.current?.(false);
    },
    [],
  );
  useEffect(() => {
    if (renaming || !refocusTab.current) return;
    refocusTab.current = false;
    tabButtonRef.current?.focus();
  }, [renaming]);
  return {
    renaming,
    tabButtonRef,
    start: () => {
      renamingRef.current = true;
      notifyRef.current?.(true);
      setRenaming(true);
    },
    finish: (fromKeyboard: boolean) => {
      renamingRef.current = false;
      notifyRef.current?.(false);
      refocusTab.current = fromKeyboard;
      setRenaming(false);
    },
  };
}

/**
 * Right-click menu for an open tab (Rename when offered, Close / Close other tabs / Close
 * all tabs). Icon-only tabs also get a tooltip naming them.
 */
function OpenTabMenu({
  label,
  actions,
  onRename,
  children,
}: {
  label: string;
  actions: OpenTabCloseActions;
  onRename?: () => void;
  children: ReactElement;
}) {
  const compact = useCompactWorkspaceTabs();
  // An icon-only tab's name tooltip opens below the tab, over the menu's first item, and
  // takes that item's click; it stays closed while the menu is open. A ref, since the
  // tooltip's delayed open can call a handler from the render before the menu opened.
  const menuOpenRef = useRef(false);
  const [tooltipOpen, setTooltipOpen] = useState(false);
  const menu = (
    <ContextMenu
      onOpenChange={(open) => {
        menuOpenRef.current = open;
        if (open) setTooltipOpen(false);
      }}
    >
      <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
      {/* Focus returning to the tab would reopen its tooltip after the menu closes. */}
      <ContextMenuContent onCloseAutoFocus={(event) => event.preventDefault()}>
        {/* The native browser view would otherwise paint over the menu. */}
        <SuppressBrowserView />
        {onRename && (
          <>
            <ContextMenuItem onSelect={onRename}>Rename</ContextMenuItem>
            <ContextMenuSeparator />
          </>
        )}
        <ContextMenuItem disabled={!actions.close} onSelect={actions.close}>
          Close
        </ContextMenuItem>
        <ContextMenuSeparator />
        <ContextMenuItem disabled={!actions.closeOthers} onSelect={actions.closeOthers}>
          Close other tabs
        </ContextMenuItem>
        <ContextMenuItem disabled={!actions.closeAll} onSelect={actions.closeAll}>
          Close all tabs
        </ContextMenuItem>
      </ContextMenuContent>
    </ContextMenu>
  );
  return compact ? (
    <WorkspaceTabTooltip
      label={label}
      open={tooltipOpen}
      onOpenChange={(open) => setTooltipOpen(open && !menuOpenRef.current)}
    >
      {menu}
    </WorkspaceTabTooltip>
  ) : (
    menu
  );
}

/**
 * An open panel, browser or side-chat tab: icon, label and close button. When the strip
 * is crowded only the icon shows, plus the close button on the active tab. With
 * `onRename`, double-clicking the tab or its menu's Rename edits the label in place.
 */
function OpenTab({
  label,
  icon: Icon,
  active,
  tabRef,
  labelClassName,
  onSelect,
  onClose,
  onRename,
  onRenamingChange,
  closeActions,
  selectDisabled = false,
  closeDisabled = false,
}: {
  label: string;
  icon: ComponentType<{ className?: string }>;
  active: boolean;
  tabRef?: Ref<HTMLDivElement>;
  labelClassName?: string;
  onSelect: () => void;
  onClose: () => void;
  onRename?: (name: string) => void;
  onRenamingChange?: (renaming: boolean) => void;
  closeActions: OpenTabCloseActions;
  /** The tab can't be picked for now, as a Chrome tab while Draw holds another's page. */
  selectDisabled?: boolean;
  /** The tab can't be closed for now. */
  closeDisabled?: boolean;
}) {
  const compact = useCompactWorkspaceTabs();
  const rename = useTabRename(onRenamingChange);
  const startRename = onRename ? rename.start : undefined;
  if (rename.renaming && onRename) {
    return (
      <div
        ref={tabRef}
        className={cn(
          "flex h-[24px] shrink-0 items-center gap-1 rounded-md px-2 text-ui font-medium leading-5",
          OPEN_TAB_ACTIVE_CLASS,
        )}
      >
        <Icon className="size-4 shrink-0" />
        <SideChatNameInput
          label={label}
          onRename={onRename}
          onDone={rename.finish}
          className="w-[16ch]"
        />
      </div>
    );
  }
  return (
    <OpenTabMenu
      label={label}
      actions={closeDisabled ? {} : { ...closeActions, close: onClose }}
      onRename={startRename}
    >
      <div
        ref={tabRef}
        className={cn(
          "flex h-[24px] items-center gap-[6px] overflow-hidden rounded-md px-2 text-ui font-medium leading-5 transition-colors",
          compact ? COMPACT_OPEN_TAB_SIZE_CLASS : OPEN_TAB_SIZE_CLASS,
          active ? OPEN_TAB_ACTIVE_CLASS : OPEN_TAB_INACTIVE_CLASS,
        )}
      >
        <button
          ref={rename.tabButtonRef}
          type="button"
          role="tab"
          aria-label={label}
          aria-selected={active}
          title={compact ? undefined : label}
          className="flex min-w-0 flex-1 items-center gap-1 disabled:opacity-50"
          disabled={selectDisabled}
          onClick={onSelect}
          onDoubleClick={startRename}
          onAuxClick={(event) => {
            if (event.button === 1) {
              event.preventDefault();
              if (!closeDisabled) onClose();
            }
          }}
        >
          <Icon className="size-4 shrink-0" />
          {!compact && <span className={cn("min-w-0 truncate", labelClassName)}>{label}</span>}
        </button>
        {(!compact || active) && (
          <button
            type="button"
            aria-label={`Close ${label}`}
            className="flex size-4 shrink-0 items-center justify-center rounded hover:bg-muted disabled:pointer-events-none disabled:opacity-40"
            disabled={closeDisabled}
            onClick={onClose}
          >
            <XIcon className="size-3" />
          </button>
        )}
      </div>
    </OpenTabMenu>
  );
}

/**
 * A tab in the mobile Side chats drawer. A nameable tab is renamed by double-tapping it
 * or, when selected, with its Rename button, which keyboards and screen readers reach.
 */
function SideChatDrawerTab({
  label,
  active,
  subagent,
  onSelect,
  onClose,
  onRename,
  onRenamingChange,
}: {
  label: string;
  active: boolean;
  subagent: boolean;
  onSelect: () => void;
  onClose: () => void;
  onRename?: (name: string) => void;
  onRenamingChange?: (renaming: boolean) => void;
}) {
  const rename = useTabRename(onRenamingChange);
  return (
    <div
      className={cn(
        "flex h-8 shrink-0 items-center gap-1.5 rounded-md px-2 text-ui font-medium",
        active ? "bg-muted text-foreground" : "text-muted-foreground",
      )}
    >
      {rename.renaming && onRename ? (
        <SideChatNameInput
          label={label}
          onRename={onRename}
          onDone={rename.finish}
          className="w-[16ch]"
        />
      ) : (
        <>
          <button
            ref={rename.tabButtonRef}
            type="button"
            role="tab"
            aria-selected={active}
            className="flex items-center gap-1"
            onClick={onSelect}
            onDoubleClick={onRename ? rename.start : undefined}
          >
            {subagent && <BotIcon className="size-4 shrink-0" />}
            <span className="max-w-[16ch] truncate">{label}</span>
          </button>
          {active && onRename && (
            <button
              type="button"
              aria-label={`Rename ${label}`}
              className="flex size-6 items-center justify-center rounded"
              onClick={rename.start}
            >
              <PencilIcon className="size-3.5" />
            </button>
          )}
        </>
      )}
      <button
        type="button"
        aria-label={`Close ${label}`}
        className="flex size-6 items-center justify-center rounded"
        onClick={onClose}
      >
        <XIcon className="size-3.5" />
      </button>
    </div>
  );
}

// ---------------------------------------------------------------------------
// NewTabMenu — the "+" affordance in the tab strip. Opens a small dropdown
// ("Open new") to spin up a Shell as a rail tab. A single "Shell" item both
// launches and picks the type: clicking its label launches the remembered
// default (the last-picked type, else the first declared name), and the item
// names that default inline — "Shell (zsh)". When several types are declared,
// the same row carries a flyout (chevron) listing the OTHER types; picking one
// launches it and remembers it as the new default. Gated on the agent's spec
// declaring terminal access — renders nothing otherwise.
//
// The "Shell" item also reflects the session's liveness so opening a shell on
// a disconnected session isn't a silent 502:
//   - online / wakeable (runner_asleep, host_asleep, starting): the item stays
//     enabled — the server transparently reconnects the runner on create (see
//     `ensure_runner_connected`). While the create is in flight on a wakeable
//     session it reads "Reconnecting…" with a spinner, since the cold wake can
//     take tens of seconds.
//   - offline (host_offline, local_stranded): the web can't reconnect from the
//     browser (a CLI `omnigent host` / `--resume` is required), so the item is
//     disabled and labeled "Offline" — the chat reconnect banner owns recovery.
// ---------------------------------------------------------------------------

/** How the "Shell" item should behave given the session's liveness. */
type ShellConnectState = "ready" | "wakeable" | "offline";

function shellConnectState(liveness: SessionLiveness | undefined): ShellConnectState {
  switch (liveness?.kind) {
    case "host_offline":
    case "local_stranded":
      return "offline";
    case "runner_asleep":
    case "host_asleep":
    case "starting":
      return "wakeable";
    // online, unknown, or absent: treat as ready (never block on an
    // unresolved poll — matches useSessionLiveness's "assume online").
    default:
      return "ready";
  }
}

const NO_EXTRA_ITEMS: readonly SpaceRailNewItem[] = [];

function NewTabMenu({
  conversationId,
  panels,
  allowShell,
  onOpenPanel,
  onOpenTerminal,
  onOpenBrowser,
  onOpenChromeBrowser,
  chromeBrowserLabel = CHROME_BROWSER_LABEL,
  chromeBrowserDisabled = false,
  onOpen,
  onOpenSideChat,
  extraItems = NO_EXTRA_ITEMS,
  onCreateStart,
  onCreateError,
  liveness,
  menuAlign,
  readOnly = false,
}: {
  conversationId: string;
  panels: readonly DefaultWorkspaceTab[];
  allowShell: boolean;
  onOpenPanel: (tab: DefaultWorkspaceTab) => void;
  /** Open a freshly-created terminal as a rail tab by its tab key. */
  onOpenTerminal: (key: string) => void;
  onOpenBrowser?: () => void;
  /** Open the live view of the browser on the session's host. */
  onOpenChromeBrowser?: () => void;
  chromeBrowserLabel?: string;
  /** The Chrome browser item is shown but can't be used for now, as while Draw is open. */
  chromeBrowserDisabled?: boolean;
  /** Called as the menu opens, before it takes focus, so its caller can note what had it. */
  onOpen?: () => void;
  /** Open a new side chat (a fork of this conversation) as a rail tab. Absent
   *  when the session can't host one (e.g. Codex uses its typed `/side`). */
  onOpenSideChat?: (menu: MenuCloseHandOff) => void;
  /** More tabs to open, after Side chat, such as a new space. */
  extraItems?: readonly SpaceRailNewItem[];
  /** Called when a shell create is initiated (before the POST resolves), so
   *  the shell can be focused as soon as its tab appears in the list. */
  onCreateStart?: () => void;
  /** Called when the shell create POST fails, so the caller can disarm the
   *  focus snapshot armed by ``onCreateStart``. */
  /** The create failed; *opened* is the shell tab opened early, if any. */
  onCreateError?: (opened?: TerminalInfo) => void;
  /** Open session's derived liveness — drives the "Shell" item's connect
   *  affordance. Absent is treated as ready. */
  liveness?: SessionLiveness;
  /** Menu edge to line up with the trigger: "end" once "+" sits at the right edge. */
  menuAlign: "start" | "end";
  /** Hide turn-producing shell creation while retaining read-only tabs. */
  readOnly?: boolean;
}) {
  const { data: agent } = useSessionAgent(conversationId);
  const create = useCreateTerminal(conversationId);
  const connectState = shellConnectState(liveness);
  // Remembered shell type, persisted across remounts/reloads. Seeded from
  // localStorage so the "+" in either strip spot agrees on the current pick.
  const [preferred, setPreferred] = useState<string | null>(() => readPreferredShell());
  // Let the menu release focus before the side chat focuses its composer.
  const menu = useMenuCloseHandOff();
  // Controlled so a launch can force the menu closed on select.
  const [menuOpen, setMenuOpen] = useState(false);
  const onMenuOpenChange = (open: boolean) => {
    if (open) onOpen?.();
    setMenuOpen(open);
  };
  // Shell access mirrors NewTerminalButton's gate: the agent's spec must
  // declare a non-empty ``terminals:`` block.
  const declaredTerminals = agent?.terminals ?? [];
  const canOpenShell = !readOnly && allowShell && declaredTerminals.length > 0;
  const hasBrowserItem = Boolean(onOpenBrowser || onOpenChromeBrowser);
  const chromeBrowserIsDefault =
    onOpenChromeBrowser !== undefined && effectiveDefaultBrowser() === "chrome";
  if (
    !canOpenShell &&
    !hasBrowserItem &&
    !onOpenSideChat &&
    extraItems.length === 0 &&
    panels.length === 0
  )
    return null;

  // The remembered shell, or the first declared type. Used only when shell
  // access is available; the menu can also contain just built-in pages.
  const defaultShell = resolveDefaultShell(declaredTerminals, preferred) as string;

  const launchShell = (name: string) => {
    setMenuOpen(false);
    // Signal the create is starting so the shell gets focused the moment its
    // tab lands in the list — not only when this POST resolves. On a waking
    // (runner-asleep) session the POST can lag the tab's arrival by seconds;
    // ``onOpenTerminal`` on success is a backstop for when it's already open.
    onCreateStart?.();
    create.launch(name, {
      onOpen: (info) => onOpenTerminal(terminalTabKey(info)),
      onError: (_error, opened) => onCreateError?.(opened),
    });
  };

  // Launch a type and remember it as the new default for next time.
  const pickShell = (name: string) => {
    setPreferred(name);
    writePreferredShell(name);
    launchShell(name);
  };

  // One declared shell → a plain "Shell" item. Several → the same row carries a
  // flyout to the other types.
  const multipleShells = declaredTerminals.length > 1;
  // The other declared types, shown in the row's flyout (the current default is
  // already named in the row itself).
  const otherShells = declaredTerminals.filter((name) => name !== defaultShell);

  // Liveness-derived affordance for the "Shell" item. A create in flight on a
  // wakeable session reads "Reconnecting…" (the server is waking the runner);
  // an offline session disables the item since the browser can't reconnect it.
  const isReconnecting = create.isPending && connectState === "wakeable";
  const shellDisabled = create.isPending || connectState === "offline";
  // Icon + label + trailing hint for the "Shell" item. The label names the
  // current default inline — "Shell (zsh)" — so the type is visible without
  // opening the flyout.
  const shellItemContent = (
    <>
      {isReconnecting ? (
        <Loader2Icon className="size-4 animate-spin" />
      ) : (
        <TerminalIcon className="size-4" />
      )}
      <span className="whitespace-nowrap">
        {isReconnecting ? "Reconnecting…" : `Shell (${defaultShell})`}
      </span>
      <span className="ml-auto flex items-center gap-2 pl-4">
        {connectState === "offline" && (
          <span className="text-sm text-muted-foreground">Offline</span>
        )}
        <WorkspaceMenuShortcut keys={NEW_TERMINAL_KEYS} />
      </span>
    </>
  );

  return (
    <DropdownMenu open={menuOpen} onOpenChange={onMenuOpenChange}>
      <WorkspaceTabTooltip label="Open new">
        <DropdownMenuTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="Open new"
            className="size-6 shrink-0 text-muted-foreground hover:text-foreground"
          >
            <PlusIcon className="size-4" />
          </Button>
        </DropdownMenuTrigger>
      </WorkspaceTabTooltip>
      {/* min-w-44 floors the content wide enough for the longest item label
          ("Reconnecting…" + spinner, and the sub-trigger's chevron) — the
          default min-w-32 tracks the 32px "+" trigger and clips it. */}
      <DropdownMenuContent
        align={menuAlign}
        className="min-w-56"
        // On close, Radix restores focus to the "+" trigger, which re-opens its
        // tooltip for a frame before blur dismisses it — a visible flash after a
        // shell launch. Suppress the focus restore to keep the tooltip closed.
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          menu.onCloseAutoFocus(event);
        }}
      >
        {/* Hide the native browser view while this menu is open so it doesn't
            paint over the dropdown (#3980). Only this rail menu needs it. */}
        <SuppressBrowserView />
        <DropdownMenuLabel>Open new</DropdownMenuLabel>
        {panels.map((tab) => {
          const { label, icon: Icon } = WORKSPACE_PANEL_TABS[tab];
          return (
            <DropdownMenuItem
              key={tab}
              onSelect={() => onOpenPanel(tab)}
              className="cursor-pointer"
            >
              <Icon className="size-4" />
              {label}
            </DropdownMenuItem>
          );
        })}
        {panels.length > 0 &&
          (hasBrowserItem || onOpenSideChat || extraItems.length > 0 || canOpenShell) && (
            <DropdownMenuSeparator />
          )}
        {onOpenBrowser && (
          <DropdownMenuItem onSelect={onOpenBrowser} className="cursor-pointer">
            <GlobeIcon className="size-4" />
            Browser
            {/* ⌘T is the desktop menu's New Browser Tab; older shells have no chord. */}
            {supportsDesktopCommands() && !chromeBrowserIsDefault && (
              <WorkspaceMenuShortcut keys={NEW_BROWSER_TAB_KEYS} className="ml-auto pl-4" />
            )}
          </DropdownMenuItem>
        )}
        {onOpenChromeBrowser && (
          <DropdownMenuItem
            onSelect={onOpenChromeBrowser}
            disabled={chromeBrowserDisabled}
            className="cursor-pointer"
          >
            <MonitorPlayIcon className="size-4" />
            {chromeBrowserLabel}
            {/* ⌘T opens the default browser's kind of tab. */}
            {onOpenBrowser && supportsDesktopCommands() && chromeBrowserIsDefault && (
              <WorkspaceMenuShortcut keys={NEW_BROWSER_TAB_KEYS} className="ml-auto pl-4" />
            )}
          </DropdownMenuItem>
        )}
        {onOpenSideChat && (
          <DropdownMenuItem onSelect={() => onOpenSideChat(menu)} className="cursor-pointer">
            <MessagesSquareIcon className="size-4" />
            Side chat
          </DropdownMenuItem>
        )}
        {extraItems.map(({ key, label, detail, icon: Icon, onSelect }) => (
          <DropdownMenuItem key={key} onSelect={onSelect} className="cursor-pointer">
            <Icon className="size-4" />
            <span className="min-w-0 truncate">{label}</span>
            {detail && <span className="ml-auto pl-4 text-muted-foreground">{detail}</span>}
          </DropdownMenuItem>
        ))}
        {canOpenShell &&
          (multipleShells ? (
            // Several types → a single "Shell (default)" row that launches the
            // default on click and reveals a flyout of the OTHER types on hover.
            // The sub-trigger's built-in chevron is hidden ([&>svg:last-child]) to
            // keep the row clean. The click handler guards on ``shellDisabled``
            // itself because Radix runs a sub-trigger's onClick before its own
            // disabled check — without the guard an offline session would still
            // fire a create.
            <DropdownMenuSub>
              <DropdownMenuSubTrigger
                disabled={shellDisabled}
                onClick={() => {
                  if (!shellDisabled) launchShell(defaultShell);
                }}
                className="cursor-pointer [&>svg:last-child]:hidden"
              >
                {shellItemContent}
              </DropdownMenuSubTrigger>
              {/* min-w-0 drops the default 96px floor so the box hugs the shell
                  name (e.g. "bash") instead of padding it out. */}
              <DropdownMenuSubContent className="min-w-0">
                <DropdownMenuLabel>Other shells</DropdownMenuLabel>
                {otherShells.map((name) => (
                  <DropdownMenuItem
                    key={name}
                    onSelect={() => pickShell(name)}
                    disabled={shellDisabled}
                    className="cursor-pointer"
                  >
                    {name}
                  </DropdownMenuItem>
                ))}
              </DropdownMenuSubContent>
            </DropdownMenuSub>
          ) : (
            // Single type → a plain launch item.
            <DropdownMenuItem
              onSelect={() => launchShell(defaultShell)}
              disabled={shellDisabled}
              className="cursor-pointer"
            >
              {shellItemContent}
            </DropdownMenuItem>
          ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

// ---------------------------------------------------------------------------
// FileTabsStrip — open file tabs rendered in the top rail tab strip, as peers
// of the fixed Files/Terminals/Agents tabs. Each tab is a cell with the
// file's basename and an "x" close button. Clicking the cell activates the
// tab (opening its viewer); clicking the x closes it. No own scroll container
// or flex-1: the parent viewport scrolls the open tabs.
// ---------------------------------------------------------------------------

/** The inline close button an icon-only file or shell tab shows while active. */
function CompactTabCloseButton({ label, onClose }: { label: string; onClose: () => void }) {
  return (
    <button
      type="button"
      aria-label={`Close ${label}`}
      className="flex size-4 items-center justify-center rounded hover:bg-muted"
      onClick={(event) => {
        event.stopPropagation();
        onClose();
      }}
    >
      <XIcon className="size-3" />
    </button>
  );
}

function FileTabsStrip({
  openFiles,
  activeFilePath,
  onFileSelect,
  onCloseFile,
  closeActionsFor,
}: {
  /** Ordered list of open file paths. */
  openFiles: string[];
  /** Currently active file path, or null when a scope/other tab is active. */
  activeFilePath: string | null;
  /** Activate a tab by path. */
  onFileSelect: (path: string) => void;
  /** Close a tab by path. */
  onCloseFile: (path: string) => void;
  /** Bulk close commands for the tab with this strip key (``file:<path>``). */
  closeActionsFor: (key: string) => OpenTabCloseActions;
}) {
  const compact = useCompactWorkspaceTabs();
  // Scroll the active tab into view when it changes (e.g. a newly opened file
  // appended past the visible edge).
  const activeTabRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    scrollTabIntoView(activeTabRef.current);
  }, [activeFilePath]);
  // Render nothing (not an empty flex row) when there are no files — an empty
  // wrapper would still consume a slot in the parent's gap-0.5 and leave a
  // phantom gap before the next element.
  if (openFiles.length === 0) return null;
  return (
    <div className="contents">
      {openFiles.map((path) => {
        const name = path.split("/").pop() ?? path;
        const active = path === activeFilePath;
        return (
          <OpenTabMenu
            key={path}
            label={path}
            actions={{ ...closeActionsFor(`file:${path}`), close: () => onCloseFile(path) }}
          >
            <div
              ref={active ? activeTabRef : undefined}
              role="button"
              tabIndex={0}
              aria-label={name}
              aria-current={active}
              title={compact ? undefined : path}
              onClick={() => onFileSelect(path)}
              onAuxClick={(e) => {
                // Middle click (button 1) closes the tab, matching browser /
                // editor tab conventions.
                if (e.button === 1) {
                  e.preventDefault();
                  onCloseFile(path);
                }
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  onFileSelect(path);
                }
              }}
              className={cn(
                // Match the fixed TabsTrigger pill's box metrics (h-24 / px-8 /
                // rounded-8 / 13px medium) so file tabs and Files/Terminals tabs
                // are the same height and the active chip lines up across both
                // sets. `group/tab` drives the hover-revealed close overlay below.
                // `overflow-hidden` clips the hover-close gradient overlay to the
                // pill's rounded corners so its rectangular edges can't poke out.
                "group/tab relative flex h-[24px] max-w-[320px] cursor-pointer items-center justify-center gap-[6px] overflow-hidden rounded-md px-2 text-ui font-medium leading-5 transition-colors",
                compact ? COMPACT_OPEN_TAB_SIZE_CLASS : OPEN_TAB_SIZE_CLASS,
                active
                  ? "bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] text-foreground"
                  : "text-muted-foreground hover:bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] hover:text-foreground",
              )}
            >
              <FileIcon className="size-4 shrink-0" />
              {compact ? (
                active && <CompactTabCloseButton label={name} onClose={() => onCloseFile(path)} />
              ) : (
                <span className="min-w-0 truncate">{name}</span>
              )}
              {/* Close button: hidden until hover, then revealed over a gradient
                that fades the truncated filename into the tab's background so
                the "x" never collides with the text. The overlay only shows on
                hover, where both active and inactive tabs share the same OPAQUE
                selection surface — fade to that exact color. (A translucent
                fade like var(--muted) would stack over the hover background and
                darken the right edge into a visible gradient patch.) */}
              {!compact && (
                <span className="absolute inset-y-0 right-0 flex items-center pl-[12px] pr-[4px] opacity-0 transition-opacity group-hover/tab:opacity-100 [background:linear-gradient(to_right,transparent,color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))_40%)]">
                  <button
                    type="button"
                    aria-label={`Close ${name}`}
                    className="flex size-6 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                    onClick={(e) => {
                      e.stopPropagation();
                      onCloseFile(path);
                    }}
                  >
                    <XIcon className="size-4" />
                  </button>
                </span>
              )}
            </div>
          </OpenTabMenu>
        );
      })}
    </div>
  );
}

// ---------------------------------------------------------------------------
// TerminalTabsStrip — open shell tabs rendered in the top rail strip, as peers
// of the open file tabs. Each tab is a cell with the shell's name and an "x"
// close button, mirroring FileTabsStrip. Clicking the cell activates the tab
// (surfacing its xterm in the content slot); clicking the x closes it. Keys are
// ``terminalTabKey`` values; the label falls back to the raw key when the
// terminal hasn't loaded into the query cache yet.
// ---------------------------------------------------------------------------

function TerminalTabsStrip({
  openTerminals,
  activeTerminalKey,
  closingKeys,
  canClose,
  labelFor,
  onSelect,
  onClose,
  closeActionsFor,
}: {
  /** Ordered list of open terminal tab keys. */
  openTerminals: string[];
  /** Currently active terminal key, or null when another tab is active. */
  activeTerminalKey: string | null;
  /** Tab keys whose close (kill) is in flight — greyed + non-interactive. */
  closingKeys: readonly string[];
  /** Whether the viewer may close (kill) a shell. Closing is server-gated on
   *  edit access, so a read-only viewer gets no close affordance. */
  canClose: boolean;
  /** Resolve a tab key to its display label (shell name / session). */
  labelFor: (key: string) => string;
  /** Activate a terminal tab by key. */
  onSelect: (key: string) => void;
  /** Close a terminal tab by key. */
  onClose: (key: string) => void;
  /** Bulk close commands for the tab with this key. */
  closeActionsFor: (key: string) => OpenTabCloseActions;
}) {
  const compact = useCompactWorkspaceTabs();
  const activeTabRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    scrollTabIntoView(activeTabRef.current);
  }, [activeTerminalKey]);
  // Render nothing (not an empty flex row) when there are no shells — an empty
  // wrapper would still consume a slot in the parent's gap-0.5 and leave a
  // phantom gap before the next element (e.g. the trailing "+").
  if (openTerminals.length === 0) return null;
  return (
    <div className="contents">
      {openTerminals.map((key) => {
        const name = labelFor(key);
        const active = key === activeTerminalKey;
        const closing = closingKeys.includes(key);
        return (
          <OpenTabMenu
            key={key}
            label={name}
            actions={{
              ...closeActionsFor(key),
              close: canClose && !closing ? () => onClose(key) : undefined,
            }}
          >
            <div
              ref={active ? activeTabRef : undefined}
              role="button"
              tabIndex={closing ? -1 : 0}
              aria-label={name}
              aria-current={active}
              aria-busy={closing}
              title={compact ? undefined : name}
              onClick={() => !closing && onSelect(key)}
              onAuxClick={(e) => {
                if (e.button === 1 && !closing && canClose) {
                  e.preventDefault();
                  onClose(key);
                }
              }}
              onKeyDown={(e) => {
                if (!closing && (e.key === "Enter" || e.key === " ")) {
                  e.preventDefault();
                  onSelect(key);
                }
              }}
              className={cn(
                // Match FileTabsStrip's pill metrics (h-24 / px-8 / rounded-md)
                // so shell and file tabs line up in the same strip.
                "group/tab relative flex h-[24px] max-w-[320px] cursor-pointer items-center justify-center gap-[6px] overflow-hidden rounded-md px-2 text-ui font-medium leading-5 transition-colors",
                compact ? COMPACT_OPEN_TAB_SIZE_CLASS : OPEN_TAB_SIZE_CLASS,
                active
                  ? "bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] text-foreground"
                  : "text-muted-foreground hover:bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] hover:text-foreground",
                // Closing: kill is in flight — dim and freeze the tab until it goes.
                closing && "pointer-events-none opacity-50",
              )}
            >
              <TerminalIcon className="size-4 shrink-0" />
              {compact ? (
                active &&
                canClose && <CompactTabCloseButton label={name} onClose={() => onClose(key)} />
              ) : (
                <span className="min-w-0 truncate text-sm">{name}</span>
              )}
              {canClose && !compact && (
                <span className="absolute inset-y-0 right-0 flex items-center pl-[12px] pr-[4px] opacity-0 transition-opacity group-hover/tab:opacity-100 [background:linear-gradient(to_right,transparent,color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))_40%)]">
                  <button
                    type="button"
                    aria-label={`Close ${name}`}
                    className="flex size-6 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                    onClick={(e) => {
                      e.stopPropagation();
                      onClose(key);
                    }}
                  >
                    <XIcon className="size-4" />
                  </button>
                </span>
              )}
            </div>
          </OpenTabMenu>
        );
      })}
    </div>
  );
}

// ---------------------------------------------------------------------------
// RailTerminalView — the xterm for the active shell tab, mounted in the rail's
// content slot. A thin wrapper around TerminalView that resolves the terminal
// id from its tab key and tracks per-terminal connection/activity status.
// ---------------------------------------------------------------------------

export function RailTerminalView({
  conversationId,
  terminalKey,
  readOnly,
  autoFocus,
}: {
  conversationId: string;
  terminalKey: string;
  readOnly: boolean;
  /** Grab keyboard focus when the WS connects. Only for a shell the user just
   *  opened by hand — a shell restored on a session switch leaves focus in the
   *  chat composer. */
  autoFocus: boolean;
}) {
  const { terminals } = useTerminals(conversationId);
  const { setTerminalConnectionState, markTerminalActive } = useTerminalStatuses(terminals);
  const terminal = terminals.find((t) => terminalTabKey(t) === terminalKey) ?? null;
  if (!terminal) {
    return (
      <div className="flex flex-1 items-center justify-center text-muted-foreground text-ui">
        Shell not available.
      </div>
    );
  }
  return (
    <div key={terminal.id} className="flex h-full min-h-0 flex-col">
      <Suspense fallback={null}>
        <TerminalView
          sessionId={conversationId}
          terminalId={terminal.id}
          readOnly={readOnly}
          focusOnConnect={autoFocus}
          directAttachUrl={terminal.directAttachUrl}
          onStateChange={(state) => setTerminalConnectionState(terminal.id, state)}
          onActivity={() => markTerminalActive(terminal.id)}
        />
      </Suspense>
    </div>
  );
}

/**
 * A side chat follows the main view's Chat/Terminal choice: in Terminal view it
 * shows its own agent terminal when it has one. The chat stays mounted behind it
 * so drafts, queued sends, and a seeded first question survive the switch.
 */
function SideChatSurface({
  childId,
  terminalReadOnly,
  children,
}: {
  childId: string;
  terminalReadOnly: boolean;
  children: ReactNode;
}) {
  const terminalFirst = useTerminalFirst();
  const followTerminal =
    terminalFirst?.isTerminalFirst === true &&
    terminalFirst.view === "terminal" &&
    !terminalFirst.isShellView &&
    !childId.startsWith("pending:");
  const { terminals } = useTerminals(followTerminal ? childId : null);
  const agentTerminal = followTerminal ? findAgentTerminal(terminals) : null;
  const chatRef = useInertRef<HTMLDivElement>(agentTerminal !== null);
  return (
    <div data-testid="side-chat-surface" className="flex min-h-0 flex-1 flex-col">
      <div
        ref={chatRef}
        className={cn("flex min-h-0 flex-1 flex-col", agentTerminal !== null && "hidden")}
      >
        {children}
      </div>
      {agentTerminal !== null && (
        <RailTerminalView
          conversationId={childId}
          terminalKey={terminalTabKey(agentTerminal)}
          readOnly={terminalReadOnly}
          autoFocus={false}
        />
      )}
    </div>
  );
}

/**
 * Props for {@link WorkspacePanel}. All state lives in AppShell; this
 * component is a pure view. Handlers wrap the AppShell setters so the
 * shell keeps single-source-of-truth over file/terminal/panel state.
 */
interface WorkspacePanelProps {
  browserActive?: boolean;
  /** Keep the panel and its viewers inside an independently scoped grid workspace. */
  contained?: boolean;
  /** Whether app-wide workspace hotkeys act here; a grid sets it on its selected cell. */
  keyboardTarget?: boolean;
  sessionHarness?: ReturnType<typeof useChatStore.getState>["sessionHarness"];
  agentId?: string | null;

  /** Active session id — panels read the workspace against it. */
  conversationId: string;
  /** Show inert panel chrome while the server session id is still pending. */
  pending?: boolean;
  /** Current rail width (px), driven by the resize handle. */
  width: number;
  /** Whether the panel is closed/collapsed (hides it from keyboard nav + assistive tech). */
  inert?: boolean;
  /**
   * Hide the panel's contents behind a placeholder while a warm session switch
   * is pending, so the outgoing session's tabs, file and tree never show under
   * the incoming session's header. Purely visual: the tree stays mounted.
   */
  masked?: boolean;
  /** Visual presence state; false collapses the panel. */
  open?: boolean;
  /** Animate this open/close transition; false keeps width changes immediate. */
  animateVisibility?: boolean;
  /** Suppress motion while the resize handle is actively dragging. */
  resizing?: boolean;
  /**
   * Props for the left-edge resize handle (onMouseDown/onKeyDown + ARIA),
   * from ``useResizableInlinePanel().handleProps``.
   */
  handleProps: React.HTMLAttributes<HTMLDivElement> & { tabIndex: number };
  /** Selected rail tab, e.g. ``"files"``. */
  rightRailTab: RightRailTab | null;
  /** Tab-strip ref used to move focus into a keyboard-opened rail. */
  tabListRef?: RefObject<HTMLDivElement | null>;
  /**
   * Switch rail tabs. AppShell owns the side effects (clearing any open
   * file + its comments + URL) so they can't drift from the tab state.
   */
  onRightRailTabChange: (next: RightRailTab | null) => void;
  /** Unpinned built-in pages opened as closable tabs for this session. */
  openPanels: DefaultWorkspaceTab[];
  onClosePanel: (tab: DefaultWorkspaceTab) => void;
  /** Whether the Files/Changes tabs are available (agent spec exposes an os_env). */
  showFilesPanel: boolean;
  showContentSearch?: boolean;
  /** Whether the Pull Requests tab is available (same on-disk-workspace gate as Files). */
  showGithubTab: boolean;
  /** Whether the session has a Tasks tab. */
  showTasksTab?: boolean;
  /** Whether the server offers a live view of a browser on the session's host. */
  showChromeBrowser?: boolean;
  /** Whether that offer is still loading; a restored Chrome browser tab waits for it. */
  chromeBrowserPending?: boolean;
  /** Whether Browser soft tabs are available — hidden without a browser bridge. */
  showBrowserTab: boolean;
  /** Mount for the desktop tool strip, outside the collapsed/inert panel. */
  toolStripHost?: HTMLElement | null;
  /** Reveal the workspace when a tool or global shortcut opens a tab. */
  onReveal?: () => void;
  /** Hide the rail; desktop Close uses it when no tab on screen can close. */
  onHide?: () => void;
  /** Put the selected file back in the address, which hiding the rail clears. */
  onRestoreFileUrl?: () => void;
  /** Count of changed files, shown as the Changes tab badge. */
  changedCount: number;
  /** How many child agents are actively working (Agents tab badge). */
  subagentsWorking: number;
  /**
   * Total agents in the session tree, main agent included (Agents tab
   * badge denominator) — starts at 1 for a lone agent.
   */
  agentCount: number;
  /**
   * The "root" session id for the Agents tab — the active session's
   * parent when inside a child, else the active id. May be null while
   * the session snapshot loads.
   */
  rootSessionId: string | null;
  /** Active file path, or null when the Files tab shows a scope view. */
  selectedFilePath: string | null;
  filePosition?: FilePosition;
  mobileFileTarget?: HTMLElement | null;
  onMobileFileClose?: () => void;
  /** Ordered list of open file tabs, shown as a strip in the Files panel. */
  openFiles: string[];
  /** Open a file in the inline viewer (adds/activates its tab). */
  openFileViewer: (path: string, options?: OpenFileOptions) => void;
  /** Close a single open file tab by path. */
  onCloseFile: (path: string) => void;
  /** Deselect the active file tab to reveal the scope view (Changed/All). */
  onShowScopeView: () => void;
  /** Surface the file viewer's comments-open state up to AppShell (it
   *  widens the rail to fit the comments column). */
  onCommentsOpenChange: (open: boolean) => void;
  onShareFile?: () => void;
  shareDisabledReason?: string;
  /** Open a shell as a rail tab (adds/activates its tab), surfacing its
   *  xterm in the content slot. */
  openTerminalTab: (key: string, options?: { focus?: boolean }) => void;
  /** Ordered list of open shell tab keys, shown as a strip beside the file
   *  tabs. */
  openTerminals: string[];
  /** Active shell tab key, or null when no shell tab is selected. */
  selectedTerminalKey: string | null;
  /** Whether the selected shell was just opened by an explicit user gesture
   *  (clicking a tab / "+"→Shell) and so may grab keyboard focus on connect.
   *  False when the shell is merely restored on a session switch — then focus
   *  stays in the chat composer. */
  autoFocusSelectedTerminal?: boolean;
  /** Tab keys whose close (terminal kill) is in flight — rendered greyed and
   *  non-interactive until they disappear. */
  closingTerminalKeys?: readonly string[];
  /** Close a single open shell tab by key. */
  onCloseTerminal: (key: string, callbacks?: ShellCloseCallbacks) => void;
  /** Close several shell tabs at once, behind a single confirmation. */
  onCloseTerminals: (keys: string[], callbacks?: ShellCloseCallbacks) => void;
  /** Whether the rail is maximized (occupies the full content area). */
  maximized: boolean;
  /** Toggle the rail's maximized state. */
  onToggleMaximized: () => void;
  /** Maximizes the rail and leaves the sidebar as it is, for space full screen. */
  onMaximizeKeepingSidebar?: () => void;
  /** Whether the sidebar is open, for a full screen space's bar. */
  sidebarOpen?: boolean;
  /** Opens the sidebar from a full screen space's bar. */
  onOpenSidebar?: (peek?: boolean) => void;
  /** Viewer's permission level (gates edit affordances). */
  permissionLevel: number | null;
  /** Changed-files sort order, shared with the viewer's prev/next order. */
  filesPanelSort: ChangedSort;
  /** Change the changed-files sort order. */
  onSortChange: (sort: ChangedSort) => void;
  /** Whether the Files panel shows dotfiles/hidden entries. */
  filesPanelShowHidden: boolean;
  /** Toggle hidden-file visibility in the Files panel. */
  onShowHiddenChange: (show: boolean) => void;
  /** Open session's derived liveness — drives the "+ New shell" menu's
   *  connect affordance (Reconnecting… / Offline). Absent is treated as
   *  ready. */
  liveness?: SessionLiveness;
  /** Called when a shell create is initiated from the "+" menu, so the new
   *  shell is focused as soon as its tab lands (not only on the create POST). */
  onShellCreateStart?: () => void;
  /** Called when the shell create POST fails, so the focus snapshot armed by
   *  ``onShellCreateStart`` is disarmed and can't grab an unrelated shell. */
  onShellCreateFailed?: (opened?: TerminalInfo) => void;
  /** Whether the mobile side-chats drawer is open. The rail is hidden on
   *  phones, so side chats render in this drawer instead. */
  mobileSideChatsOpen?: boolean;
  /** Open or close the mobile side-chats drawer. */
  onMobileSideChatsOpenChange?: (open: boolean) => void;
  /** Reports whether a side-chat or sub-agent tab is open, so a phone can reach the drawer. */
  onHasSideChatTabsChange?: (hasSideChatTabs: boolean) => void;
  /** Opens a sub-agent from the Agents tab as a rail tab; absent where unsupported (Grid panes). */
  subagentPanelOpener?: SubagentPanelOpener;
}

/** A Chrome browser entry in the rail: a Chrome tab, a new one opening, or the single tab. */
type ChromeRailTab =
  | { kind: "tab"; key: string; id: string; label: string }
  | { kind: "opening"; key: string; openingKey: string; label: string }
  | { kind: "single"; key: "chrome-browser"; label: string };

/** A closed tab that Reopen Closed Tab (⇧⌘T) can bring back. */
type ClosedTab =
  | { kind: "file"; path: string }
  | { kind: "panel"; tab: DefaultWorkspaceTab }
  | { kind: "browser"; url: string | undefined }
  | { kind: "chrome-browser"; url: string | undefined };

// Newest last, per session. Shells and side chats end when closed, so they aren't kept.
const closedTabsBySession = new Map<string, ClosedTab[]>();
// Browser tabs still reopening keep their place in the history in case that fails.
const reopeningTabs = new WeakSet<ClosedTab>();
// Browser views being closed, across mounts of the rail, so a second Close of one (from a
// rail mounted since) doesn't record it twice.
const closingBrowserViews = new Set<string>();

// A close takes its place in the history when it starts, so a browser tab whose close
// finishes after a later close still reopens after it.
let lastCloseOrder = 0;
const closeOrders = new WeakMap<ClosedTab, number>();
function nextCloseOrder(): number {
  lastCloseOrder += 1;
  return lastCloseOrder;
}

function rememberClosedTab(
  conversationId: string,
  tab: ClosedTab,
  order: number = nextCloseOrder(),
): void {
  closeOrders.set(tab, order);
  const closed = closedTabsBySession.get(conversationId) ?? [];
  const later = closed.findIndex((entry) => (closeOrders.get(entry) ?? 0) > order);
  const next =
    later === -1 ? [...closed, tab] : [...closed.slice(0, later), tab, ...closed.slice(later)];
  closedTabsBySession.set(conversationId, next.slice(-20));
}

function forgetClosedTab(conversationId: string, tab: ClosedTab): void {
  const closed = closedTabsBySession.get(conversationId) ?? [];
  if (closed.includes(tab)) closed.splice(closed.indexOf(tab), 1);
}

/**
 * Where a just-opened browser tab returns when it closes before the user
 * switches away, as in a browser: the rail tab that was on screen, whether the
 * rail was open, and where keyboard focus was.
 */
interface ReturnPoint {
  tabId: string;
  railTab: string | null;
  railOpen: boolean;
  /** An element outside the rail (such as the chat box), that tab's page or address bar, or the rail. */
  focus: { element: HTMLElement } | { browser: "address" | "page" } | { rail: true } | null;
  /** Set once the new tab is on screen; switching away after that forgets the point. */
  shown: boolean;
}

/**
 * WorkspacePanel — the desktop right "Workspace" rail, rendered as a
 * floating card (bg-card, rounded, bordered, shadowed) sitting below the
 * full-width chat header band. Internally tabbed between Files, Changes,
 * Terminals and Agents so each can claim the full rail height
 * instead of competing for a vertically-split slot.
 *
 * Desktop-only (``hidden md:flex``): on mobile the rail's contents are
 * reached via the header's session-menu FAB → full-screen drawers. The
 * card is drag-resizable via a handle on its left edge.
 *
 * Render gating (default-open, hidden while a push panel owns the
 * right side) lives in AppShell — this component assumes it should
 * render when mounted.
 */
function WorkspacePanelImpl({
  conversationId,
  browserActive = true,
  contained = false,
  keyboardTarget = !contained,
  sessionHarness,
  agentId,
  pending = false,
  width,
  handleProps,
  inert,
  masked = false,
  open = true,
  animateVisibility = false,
  resizing = false,
  rightRailTab,
  tabListRef,
  onRightRailTabChange,
  openPanels,
  onClosePanel,
  showFilesPanel,
  showContentSearch = false,
  showGithubTab,
  showTasksTab = false,
  showChromeBrowser = false,
  chromeBrowserPending = false,
  showBrowserTab,
  toolStripHost = null,
  onReveal,
  onHide,
  onRestoreFileUrl,
  changedCount,
  subagentsWorking,
  agentCount,
  rootSessionId,
  selectedFilePath,
  filePosition,
  mobileFileTarget = null,
  onMobileFileClose,
  openFiles,
  openFileViewer,
  onCloseFile,
  onShowScopeView,
  onCommentsOpenChange,
  onShareFile,
  shareDisabledReason,
  openTerminalTab,
  openTerminals,
  selectedTerminalKey,
  autoFocusSelectedTerminal = false,
  closingTerminalKeys = NO_CLOSING_TERMINALS,
  onCloseTerminal,
  onCloseTerminals,
  maximized,
  onToggleMaximized,
  onMaximizeKeepingSidebar,
  sidebarOpen,
  onOpenSidebar,
  permissionLevel,
  filesPanelSort,
  onSortChange,
  filesPanelShowHidden,
  onShowHiddenChange,
  liveness,
  onShellCreateStart,
  onShellCreateFailed,
  mobileSideChatsOpen = false,
  onMobileSideChatsOpenChange,
  onHasSideChatTabsChange,
  subagentPanelOpener,
}: WorkspacePanelProps) {
  const canMutateWorkspace = isEditorLevel(permissionLevel);
  const contentSearchInputRef = useRef<HTMLInputElement>(null);
  const [contentSearchFocusSession, setContentSearchFocusSession] = useState<string | null>(null);
  const railRef = useRef<HTMLElement | null>(null);
  const railContentRef = useRef<HTMLDivElement | null>(null);
  const [headerHost, setHeaderHost] = useState<HTMLDivElement | null>(null);
  const browsers = useBrowserTabs(conversationId);
  const chromeBrowser = useChromeBrowserTab(conversationId);
  const sideChats = useSideChats(conversationId);
  const mobileViewport = useIsMobileViewport();
  const isMobile = mobileViewport && !contained;
  const toolStripRendered = toolStripHost !== null && !mobileViewport && !contained;
  const panelHeader = toolStripRendered ? headerHost : null;
  // The spaces shown beside the session, as tabs after its side chats.
  const spaceRail = useSpaceRailTabState(conversationId, {
    readOnly: pending || !isEditorLevel(permissionLevel),
    showing: rightRailTab === "space" && selectedFilePath === null && selectedTerminalKey === null,
    onShow: () => onRightRailTabChange("space"),
    onReveal,
    maximized,
    onMaximizedChange: (next) => {
      if (next === maximized) return;
      if (next && onMaximizeKeepingSidebar) onMaximizeKeepingSidebar();
      else onToggleMaximized();
    },
    // Phones have no rail: a requested space covers the session in its own drawer.
    mobile: isMobile,
    routed: !contained,
    panelOpen: open,
  });
  // The server refuses everyone but the root's owner grant, admins included, so others get
  // no entry or tab. Until the session says, a restored tab waits rather than closing.
  const sessionOwner = useIsSessionOwner(conversationId);
  const chromeBrowserAllowed = showChromeBrowser && sessionOwner === true;
  const chromeBrowserWaiting = chromeBrowserPending || (showChromeBrowser && sessionOwner === null);
  const activeView = resolveWorkspaceActiveView(
    {
      rightRailTab,
      selectedFilePath,
      selectedTerminalKey,
      selectedBrowserId: browsers.selected,
      selectedSideChatId: sideChats.selected,
      chromeBrowserOpen: chromeBrowser.open,
      selectedSpaceKey: spaceRail.selected,
    },
    {
      terminalPresent: (key) => openTerminals.includes(key),
      showBrowserTab,
      showChromeBrowser: chromeBrowserAllowed,
      showGithubTab,
      showTasksTab: showTasksTab && Boolean(conversationId),
      showContentSearch,
      hasAgentTree: Boolean(rootSessionId),
      mobile: isMobile,
    },
  );
  const { browserSelected, chromeBrowserSelected, sideChatSelected, spaceSelected } = activeView;
  const chromeBrowserTabShown = chromeBrowserAllowed && chromeBrowser.open;
  // Once the host lists them, each of the session's Chrome tabs is a rail tab, as Browser
  // pages are, and so is each new tab until the host opens it. Until then, or with a host
  // that can't open or close tabs, one tab stands for the Chrome browser.
  const chromeOpeningTabs = chromeBrowser.opening.map((tab): ChromeRailTab => ({
    kind: "opening",
    key: `chrome-opening:${tab.key}`,
    openingKey: tab.key,
    label: tab.title.trim() || "New tab",
  }));
  const chromeRailTabs: ChromeRailTab[] = !chromeBrowserTabShown
    ? []
    : chromeBrowser.tabs && chromeBrowser.tabs.length > 0
      ? [
          ...chromeBrowser.tabs.map((tab): ChromeRailTab => ({
            kind: "tab",
            key: `chrome-tab:${tab.id}`,
            id: tab.id,
            label: browserPageLabel(tab, "New tab"),
          })),
          ...chromeOpeningTabs,
        ]
      : chromeOpeningTabs.length > 0 && chromeBrowser.tabs !== undefined
        ? chromeOpeningTabs
        : [
            {
              kind: "single",
              key: "chrome-browser",
              label: toolStripRendered && !showBrowserTab ? "Browser" : CHROME_BROWSER_LABEL,
            },
            ...chromeOpeningTabs,
          ];
  const chromeRailTabActive = (tab: ChromeRailTab) =>
    chromeBrowserSelected &&
    ((tab.kind === "single" && chromeBrowser.selectedOpeningKey === null) ||
      (tab.kind === "tab" && tab.id === chromeBrowser.selectedTabId) ||
      (tab.kind === "opening" && tab.openingKey === chromeBrowser.selectedOpeningKey));
  const openChromeBrowser = () => {
    chromeBrowser.setOpen(true);
    onRightRailTabChange("chrome-browser");
    onReveal?.();
  };
  // Draw holds a still of the Chrome tab on screen, per session, so while it is open the rail
  // neither switches, closes nor opens Chrome tabs. Leaving for another kind of tab closes Draw.
  const chromeDrawing = useChromeBrowserDrawing(conversationId);
  const chromeTabHeld = (tab: ChromeRailTab) => chromeDrawing && !chromeRailTabActive(tab);
  const showChromeTab = (tab: ChromeRailTab) => {
    if (chromeTabHeld(tab)) return;
    if (tab.kind === "tab") chromeBrowser.select(tab.id);
    else if (tab.kind === "opening") chromeBrowser.selectOpening(tab.openingKey);
    openChromeBrowser();
  };
  // The session whose Chrome browser takes the cursor in its address bar once, if its tab is new.
  const [chromeAddressFocus, setChromeAddressFocus] = useState<string | null>(null);
  const clearChromeAddressFocus = useCallback(() => setChromeAddressFocus(null), []);
  // Leaving it, or the session, before its page showed drops the ask, so a later visit leaves
  // focus where it is.
  const chromeShownRef = useRef({ selected: chromeBrowserSelected, conversationId });
  useEffect(() => {
    const shown = chromeShownRef.current;
    if (shown.conversationId !== conversationId || (shown.selected && !chromeBrowserSelected)) {
      setChromeAddressFocus(null);
    }
    chromeShownRef.current = { selected: chromeBrowserSelected, conversationId };
  }, [chromeBrowserSelected, conversationId]);
  // A new Chrome tab, as Open new and ⌘T make one, shown in the rail until the host opens it.
  // Opening the Chrome browser while it isn't in the rail shows what the session already
  // has, or the host's own blank tab.
  const openNewChromeTab = (url?: string, onResult?: (result: ChromeNewTabResult) => void) => {
    if (chromeDrawing) return;
    // Once the Chrome browser is in the rail, even before the host has listed its tabs.
    if (chromeBrowser.open || url !== undefined || onResult !== undefined) {
      chromeBrowser.openTab({ url }, onResult);
    } else {
      // The pane focuses a new tab it opens itself; this one is the host's, if it's new.
      setChromeAddressFocus(conversationId);
    }
    openChromeBrowser();
  };
  const closeChromeRailTab = (tab: ChromeRailTab) => {
    if (chromeDrawing) return;
    if (tab.kind === "single") {
      chromeBrowser.setOpen(false);
    } else if (tab.kind === "opening") {
      chromeBrowser.cancelOpening(tab.openingKey);
    } else {
      const page = chromeBrowser.tabs?.find((each) => each.id === tab.id);
      const closed: ClosedTab = { kind: "chrome-browser", url: page?.url };
      rememberClosedTab(conversationId, closed);
      chromeBrowser.close(tab.id, {
        whileShown: chromeBrowserSelected,
        // The tab stays open, so there is nothing to reopen.
        onRefused: () => forgetClosedTab(conversationId, closed),
      });
    }
  };
  // With Chrome browser as the default browser, links opened in this session land in its tab.
  const openChromeBrowserRef = useRef(openChromeBrowser);
  openChromeBrowserRef.current = openChromeBrowser;
  const takesChromeBrowserLinks = chromeBrowserAllowed && !pending && !contained;
  useEffect(() => {
    if (!takesChromeBrowserLinks) return;
    return registerChromeBrowserLinkHandler(conversationId, (url) => {
      if (url !== null) queueChromeBrowserLink(conversationId, url);
      openChromeBrowserRef.current();
      return true;
    });
  }, [conversationId, takesChromeBrowserLinks]);
  const terminalShown = activeView.terminalKey !== null;
  // In full screen a space shows alone: the strip holds its controls and Open session.
  const spaceFullScreen = maximized && spaceSelected;
  const [spaceToolbar, setSpaceToolbar] = useState<HTMLElement | null>(null);
  const fullScreenLabel = maximized ? "Exit full screen" : "Full screen";
  const returnPointRef = useRef<ReturnPoint | null>(null);
  // Shells the user confirmed closing, by strip key, so a slow kill isn't requested again.
  // Entries go once their tab leaves or the kill fails.
  const closeIntentsRef = useRef(new Set<string>());
  // The latest returnFrom, so a close that finishes later uses the tabs open by then.
  const returnFromRef = useRef<(point: ReturnPoint) => void>(() => {});
  // Bumped when the session changes or this rail unmounts, so late work can tell it left.
  const sessionVisitRef = useRef(0);
  // A return point belongs to its session: leaving the session, or this rail unmounting,
  // drops it, so a close that finishes later can't change the rail shown then.
  useEffect(
    () => () => {
      returnPointRef.current = null;
      sessionVisitRef.current += 1;
    },
    [conversationId],
  );
  // One-shot focus for a browser tab's pane: its address bar or its page.
  const [browserFocus, setBrowserFocus] = useState<{
    viewId: string;
    target: "address" | "page";
  } | null>(null);
  const clearBrowserFocus = useCallback(() => setBrowserFocus(null), []);
  const closeBrowserTab = async (tabId: string) => {
    const viewId = browserViewId(conversationId, tabId);
    if (closingBrowserViews.has(viewId)) return;
    closingBrowserViews.add(viewId);
    const order = nextCloseOrder();
    const returnPoint = returnPointRef.current?.tabId === tabId ? returnPointRef.current : null;
    try {
      // Just after returning to a session the strip may not have the page yet; the view does.
      let url: string | undefined;
      const result = await browsers.close(tabId, {
        beforeClose: async () => {
          url = await browsers.pageUrl(tabId);
        },
      });
      if (result === "failed") {
        toast.error("Couldn't close browser tab. Try again.");
        return;
      }
      // "kept": an agent navigation reused the tab, so nothing closed.
      if (result === "kept") return;
      rememberClosedTab(conversationId, { kind: "browser", url }, order);
      // Switching tabs while the close was pending forgot the point; don't undo that switch.
      if (returnPoint && returnPointRef.current === returnPoint) returnFromRef.current(returnPoint);
    } finally {
      closingBrowserViews.delete(viewId);
    }
  };
  const activeBrowserRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    scrollTabIntoView(activeBrowserRef.current);
  }, [
    browsers.selected,
    chromeBrowser.selectedTabId,
    chromeBrowser.selectedOpeningKey,
    rightRailTab,
  ]);
  const guardFileNavigation = useContext(FileViewerContext)?.guardFileNavigation;
  // The browser page that took keyboard focus from this page, if any. Clicking into
  // a page leaves this page's focus where it was, so only the shell can tell.
  // `pending` is the shell's answer while it's still on its way.
  const pageFocusRef = useRef<{ viewId: string | null; pending: Promise<string | null> | null }>({
    viewId: null,
    pending: null,
  });
  useEffect(() => {
    const onWindowBlur = () => {
      const query = focusedBrowserView();
      pageFocusRef.current = { viewId: null, pending: query };
      void query.then((viewId) => {
        if (pageFocusRef.current.pending === query)
          pageFocusRef.current = { viewId, pending: null };
      });
    };
    // Focus moving within this page means no browser page has it.
    const onFocusIn = () => {
      pageFocusRef.current = { viewId: null, pending: null };
    };
    window.addEventListener("blur", onWindowBlur);
    document.addEventListener("focusin", onFocusIn);
    return () => {
      window.removeEventListener("blur", onWindowBlur);
      document.removeEventListener("focusin", onFocusIn);
    };
  }, []);
  // What had focus when the "+" menu opened, since the menu takes it.
  const menuOriginRef = useRef<{ element: Element | null; page: typeof pageFocusRef.current }>({
    element: null,
    page: { viewId: null, pending: null },
  });
  const noteMenuOrigin = useCallback(() => {
    menuOriginRef.current = { element: document.activeElement, page: pageFocusRef.current };
  }, []);
  const addBrowserFromMenu = () => {
    const { element, page } = menuOriginRef.current;
    if (!page.pending) {
      addBrowser(page.viewId, element);
      return;
    }
    // The shell may still be answering which page had focus when the menu opened. A tab
    // asked for in a session the user has since left isn't opened in the next one's rail.
    const visit = sessionVisitRef.current;
    void page.pending.then((viewId) => {
      if (sessionVisitRef.current === visit) addBrowser(viewId, element);
    });
  };
  // `focusedViewId` names the browser page that had keyboard focus, if any, and
  // `focusBefore` the element that had it.
  const addBrowser = (
    focusedViewId: string | null = null,
    focusBefore: Element | null = document.activeElement,
  ) => {
    const active = focusBefore;
    const inRail = railRef.current?.contains(active) === true;
    let focus: ReturnPoint["focus"] = null;
    if (browserSelected && focusedViewId !== null && focusedViewId === browsers.viewId) {
      focus = { browser: "page" };
    } else if (inRail) {
      focus =
        browserSelected && active instanceof HTMLInputElement
          ? { browser: "address" }
          : { rail: true };
    } else if (
      !inRail &&
      active instanceof HTMLElement &&
      active !== document.body &&
      !active.closest('[role="menu"]')
    ) {
      focus = { element: active };
    }
    const openBrowser = () => {
      const tabId = browsers.add();
      returnPointRef.current = {
        tabId,
        railTab: panelOptions.find((option) => option.active)?.key ?? null,
        railOpen: open,
        focus,
        shown: false,
      };
      setBrowserFocus({ viewId: browserViewId(conversationId, tabId), target: "address" });
      onRightRailTabChange("browser");
      onReveal?.();
    };
    // A new browser tab replaces the file on screen, so its viewer confirms unsaved edits first.
    if (selectedFilePath !== null && guardFileNavigation) {
      guardFileNavigation(null, undefined, openBrowser);
    } else {
      openBrowser();
    }
  };
  useDesktopCommand(
    "new-browser-tab",
    showBrowserTab && !pending && !contained
      ? (event) => {
          // The new browser tab is the default browser's kind.
          if (chromeBrowserAllowed && effectiveDefaultBrowser() === "chrome") openNewChromeTab();
          else addBrowser(event.browserViewId);
        }
      : null,
  );

  // ── Side chats: rail tabs backed by forked child conversations. ──────────
  // Open tabs stay reachable even where this viewer can't start a side chat.
  const hasSideChatTabs = sideChats.tabs.length > 0;
  useEffect(() => {
    onHasSideChatTabsChange?.(hasSideChatTabs);
    return () => onHasSideChatTabsChange?.(false);
  }, [hasSideChatTabs, onHasSideChatTabsChange]);
  const activeHarness = useChatStore((s) => s.sessionHarness);
  const sideChatHarness = sessionHarness === undefined ? activeHarness : sessionHarness;
  const sideChatToOpen = useChatStore((s) => s.sideChatToOpen);
  const clearSideChatToOpen = useChatStore((s) => s.clearSideChatToOpen);
  const activeSideChatRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    scrollTabIntoView(activeSideChatRef.current);
  }, [sideChats.selected, rightRailTab]);
  // A side chat the server just created (Codex's native fork, or the generic
  // fork) announces itself via `sideChatToOpen`. If a pending tab is awaiting,
  // rekey it in place; otherwise open a fresh tab. AppShell reveals the rail.
  useEffect(() => {
    if (sideChatToOpen === null) return;
    // Only the parent that owns this side chat consumes (and clears) the signal
    // — a fork that resolves after the user navigated elsewhere waits for its
    // own parent's rail rather than landing in whatever conversation is on
    // screen now.
    if (sideChatToOpen.parentId !== conversationId) return;
    const { childId } = sideChatToOpen;
    const subagentId = subagentSessionIdFromTab(childId);
    if (subagentId !== null && sideChats.tabs.includes(subagentId)) {
      // Already open as a side chat (a Codex /side fork is listed as a sub-agent).
      sideChats.select(subagentId);
    } else if (childId.startsWith("pending:") || subagentId !== null) {
      // "Ask in side chat" (a not-yet-forked tab) and sub-agent tabs (an
      // existing session) must not take a slot in the Codex awaiting queue.
      sideChats.open(childId);
    } else {
      // Codex's fork fills the oldest pending tab waiting on this parent; the
      // generic path rekeys its own tab directly (see startPendingSideChat).
      const awaiting = useChatStore.getState().takeAwaitingSideChatDraft(conversationId);
      if (awaiting !== undefined) {
        sideChats.rekey(awaiting, childId);
        useChatStore.getState().clearSideChatComposer(awaiting);
      } else {
        // Generic already rekeyed its own tab; this just re-selects it (idempotent).
        sideChats.open(childId);
      }
    }
    onRightRailTabChange("sidechat");
    clearSideChatToOpen();
  }, [sideChatToOpen, conversationId, sideChats, onRightRailTabChange, clearSideChatToOpen]);
  // "New side chat" opens an EMPTY tab; the fork isn't created until the first
  // message is sent in it (startPendingSideChat below). Offered on every harness
  // that supports side chat.
  const activeAgentId = useChatStore((s) => s.boundAgentId);
  const parentAgentId = agentId === undefined ? activeAgentId : agentId;
  const canStartSideChat = useCanStartSideChat(conversationId, permissionLevel);
  const discoverSideChats = !pending && supportsSideChat(sideChatHarness, canStartSideChat);
  const { data: savedSideChats, isLoading: savedSideChatsLoading } = useQuery({
    queryKey: sideChatsQueryKey(conversationId),
    queryFn: ({ signal }) => fetchSideChats(conversationId, signal),
    enabled: discoverSideChats,
  });
  const restoreSideChats = sideChats.restore;
  useEffect(() => {
    if (savedSideChats && discoverSideChats) {
      restoreSideChats(savedSideChats.map((chat) => chat.id));
    }
  }, [savedSideChats, discoverSideChats, restoreSideChats]);
  const onNewSideChat =
    canMutateWorkspace && supportsSideChat(sideChatHarness, canStartSideChat)
      ? (menu?: MenuCloseHandOff) => {
          // Replace the old composer on selection. Only focus waits for the menu to close.
          const pendingId = sideChats.openPending();
          onRightRailTabChange("sidechat");
          const focus = () => useChatStore.getState().requestSideChatFocus(pendingId);
          if (!menu) return focus();
          menu.runAfterClose(() => {
            const key = `sidechat:${pendingId}`;
            if (
              mountedRef.current &&
              panelOptionsRef.current.some((tab) => tab.key === key && tab.active)
            ) {
              focus();
            }
          });
        }
      : undefined;
  // First message sent in a pending side-chat tab: create the fork now. The
  // pending tab stays put and is rekeyed to the real child once it arrives (via
  // the sideChatToOpen effect above), so there's no disappear/reappear.
  const startPendingSideChat = (pendingId: string, text: string): Promise<void> =>
    startSideChat({
      conversationId,
      harness: sideChatHarness,
      parentAgentId,
      draftKey: pendingId,
      text,
      onCreated: (childId) => sideChats.rekey(pendingId, childId),
    });
  // The selected side chat's pane, shown in the rail or the mobile drawer. A
  // `pending:` tab has no child yet; its first send creates the fork.
  useEffect(() => {
    if (!showContentSearch || !showFilesPanel || pending || isMobile) return;
    const handleKeyDown = (event: globalThis.KeyboardEvent) => {
      if (!isContentSearchChord(event) || event.repeat || event.isComposing) return;
      event.preventDefault();
      event.stopPropagation();
      onRightRailTabChange("content-search");
      onReveal?.();
      setContentSearchFocusSession(conversationId);
    };
    // Capture so workspace search also works from Monaco and terminal inputs.
    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [
    showContentSearch,
    showFilesPanel,
    pending,
    isMobile,
    onRightRailTabChange,
    onReveal,
    conversationId,
  ]);
  useEffect(() => {
    if (contentSearchFocusSession === null) return;
    if (
      contentSearchFocusSession !== conversationId ||
      rightRailTab !== "content-search" ||
      selectedFilePath !== null ||
      terminalShown
    ) {
      setContentSearchFocusSession(null);
      return;
    }
    // A reopening rail may not take focus on its first frame, so retry for a few frames.
    let frame = 0;
    let attempts = 0;
    // A press, key or focus move by the user while the request waits wins over the retry.
    // Window capture sees keys that other window-capture shortcuts stop from propagating.
    const abandon = (event: Event) => {
      if (event.type === "focusin" && event.target === contentSearchInputRef.current) return;
      // Pressing or holding the shortcut again asks for the same focus, so it keeps the retry.
      if (event instanceof globalThis.KeyboardEvent && isContentSearchChord(event)) return;
      cancelAnimationFrame(frame);
      setContentSearchFocusSession(null);
    };
    for (const type of SEARCH_FOCUS_ABANDON_EVENTS) {
      window.addEventListener(type, abandon, true);
    }
    const focusSearch = () => {
      const input = contentSearchInputRef.current;
      input?.focus();
      attempts += 1;
      if ((input !== null && document.activeElement === input) || attempts >= SEARCH_FOCUS_FRAMES) {
        setContentSearchFocusSession(null);
        return;
      }
      frame = requestAnimationFrame(focusSearch);
    };
    // A rail that is closed or inert, such as a narrow window still widening, waits to try.
    if (open && !inert) focusSearch();
    return () => {
      cancelAnimationFrame(frame);
      for (const type of SEARCH_FOCUS_ABANDON_EVENTS) {
        window.removeEventListener(type, abandon, true);
      }
    };
  }, [
    contentSearchFocusSession,
    conversationId,
    open,
    inert,
    rightRailTab,
    selectedFilePath,
    terminalShown,
  ]);
  const subagentTabLabels = useSubagentTabLabels(sideChats.tabs);
  // Number only side chats so their labels stay put as sub-agent tabs open and close
  // (or are renamed); a user-chosen name replaces the number.
  const chatTabLabels: Record<string, string> = {};
  let sideChatNumber = 0;
  for (const tabId of sideChats.tabs) {
    if (subagentTabLabels[tabId] !== undefined) {
      chatTabLabels[tabId] = subagentTabLabels[tabId];
      continue;
    }
    sideChatNumber += 1;
    chatTabLabels[tabId] = sideChats.names[tabId] ?? `Side chat ${sideChatNumber}`;
  }
  // Side chats (not sub-agent tabs) can be named once the account is known.
  const renameSideChatFor = (tabId: string) =>
    sideChats.canRename && subagentSessionIdFromTab(tabId) === null
      ? (name: string) => sideChats.rename(tabId, name)
      : undefined;
  const railInertRef = useInertRef<HTMLElement>(inert ?? false, railRef);
  const maskPlaceholderRef = useMaskFocusPark(masked, railRef);
  const selectedSideChat = sideChats.selected;
  const selectedSubagentId =
    selectedSideChat === null ? null : subagentSessionIdFromTab(selectedSideChat);
  const renderSelectedSideChatPane = () => {
    if (selectedSideChat === null) return null;
    if (selectedSubagentId !== null) {
      return (
        <SubagentTabPane
          key={selectedSideChat}
          sessionId={selectedSubagentId}
          label={chatTabLabels[selectedSideChat] ?? SUBAGENT_TAB_FALLBACK_LABEL}
        />
      );
    }
    return (
      <SideChatSurface
        key={selectedSideChat}
        childId={selectedSideChat}
        terminalReadOnly={!isOwnerLevel(permissionLevel)}
      >
        <SideChatPane
          childId={selectedSideChat}
          selectionParentId={
            (isMobile ? mobileSideChatsOpen : open && sideChatSelected) ? conversationId : undefined
          }
          onStart={(text) => startPendingSideChat(selectedSideChat, text)}
          pendingHarness={sideChatHarness}
          // Editors leave read-only to the pane (closed chats); others can't send.
          readOnly={canMutateWorkspace ? undefined : true}
        />
      </SideChatSurface>
    );
  };
  const selectedSideChatPane = renderSelectedSideChatPane();
  const closeSpace = (key: string) => {
    if (spaceRail.canClose) spaceRail.close(key);
  };
  const spaceStripState = { ...spaceRail, close: (key: string) => closeSpace(key) };
  const closeSideChat = (childId: string) => stopSideChat(childId, () => sideChats.close(childId));

  // Closing the file on screen asks its viewer first, which confirms before
  // dropping edits it hasn't saved. Other file tabs have no mounted editor.
  // Memoized so FileViewer's Escape-to-close effect doesn't re-subscribe its
  // window keydown listener on every render — an inline arrow would change
  // identity each render and thrash the effect's add/remove cycle.
  // Closes a file tab without asking its viewer about unsaved edits.
  const closeFileNow = useCallback(
    (path: string) => {
      rememberClosedTab(conversationId, { kind: "file", path });
      onCloseFile(path);
    },
    [conversationId, onCloseFile],
  );
  const closeFile = useCallback(
    (path: string) => {
      const close = () => closeFileNow(path);
      if (path === selectedFilePath && guardFileNavigation) {
        guardFileNavigation(null, undefined, close);
      } else {
        close();
      }
    },
    [closeFileNow, guardFileNavigation, selectedFilePath],
  );
  const handleCloseTab = useCallback(() => {
    if (selectedFilePath !== null) closeFile(selectedFilePath);
  }, [closeFile, selectedFilePath]);
  const closePanel = (tab: DefaultWorkspaceTab) => {
    rememberClosedTab(conversationId, { kind: "panel", tab });
    onClosePanel(tab);
  };
  // Resolve shell tab keys to display labels. The terminals list is already
  // fetched elsewhere for the session, so this shares the same query cache.
  const {
    terminals,
    isLoading: terminalsLoading,
    isFetching: terminalsFetching,
  } = useTerminals(conversationId);
  // Observe Open new's cached capabilities without starting another discovery request.
  const { data: sessionAgent } = useQuery<Agent>({
    queryKey: ["session-agent", conversationId],
    queryFn: skipToken,
  });
  const createTerminal = useCreateTerminal(conversationId);
  const terminalLabelFor = useCallback(
    (key: string) => {
      const t = terminals.find((term) => terminalTabKey(term) === key);
      if (!t) return key.replace(/^terminal:/, "");
      return terminalDisplayLabel(t);
    },
    [terminals],
  );
  const defaultTab = readDefaultWorkspaceTab();
  const tabOrder = [defaultTab, ...defaultWorkspaceTabs.filter((tab) => tab !== defaultTab)];
  const availablePanels = tabOrder.filter((tab) => {
    if (tab === "subagents") return true;
    if (tab === "github") return pending || showGithubTab;
    if (tab === "tasks") return showTasksTab;
    return pending || showFilesPanel;
  });
  const pinnedTabs = readPinnedWorkspaceTabs();
  const visiblePermanentTabs = [
    ...availablePanels.filter((tab) => pinnedTabs.includes(tab)),
    ...(showContentSearch && (pending || showFilesPanel) ? ["content-search" as const] : []),
  ];
  const unpinnedTabs = availablePanels.filter((tab) => !pinnedTabs.includes(tab));
  const visibleOpenPanels = openPanels.filter((tab) => unpinnedTabs.includes(tab));
  // Shells close only once the user confirms and their kill succeeds.
  const shellCloseCallbacks = (keys: string[]): ShellCloseCallbacks => ({
    onConfirmed: () => {
      for (const key of keys) closeIntentsRef.current.add(key);
    },
    onFailed: (key) => closeIntentsRef.current.delete(key),
  });
  const closeTerminal = (key: string) => onCloseTerminal(key, shellCloseCallbacks([key]));
  const activePanelRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    scrollTabIntoView(activePanelRef.current);
  }, [rightRailTab]);
  const openTabKeys = [
    ...visibleOpenPanels,
    ...openFiles.map((path) => `file:${path}`),
    ...openTerminals,
    ...(showBrowserTab ? browsers.tabs : []).map((tabId) => `browser:${tabId}`),
    ...chromeRailTabs.map((tab) => tab.key),
    ...sideChats.tabs.map((childId) => `sidechat:${childId}`),
    ...spaceRail.tabs.map((tab) => `space:${tab.key}`),
  ];
  const openTabsSignature = JSON.stringify(openTabKeys);
  // Forget confirmed shell closes once their tab leaves or the session changes.
  const previousTabsRef = useRef({ conversationId, signature: openTabsSignature });
  useEffect(() => {
    const previous = previousTabsRef.current;
    previousTabsRef.current = { conversationId, signature: openTabsSignature };
    if (previous.conversationId !== conversationId) {
      closeIntentsRef.current.clear();
      return;
    }
    const current: string[] = JSON.parse(openTabsSignature);
    for (const key of JSON.parse(previous.signature) as string[]) {
      if (!current.includes(key)) closeIntentsRef.current.delete(key);
    }
  }, [conversationId, openTabsSignature]);
  const newTabMenu = (menuAlign: "start" | "end") => (
    <NewTabMenu
      conversationId={conversationId}
      panels={toolStripRendered ? [] : unpinnedTabs}
      allowShell={!toolStripRendered || isEditorLevel(permissionLevel)}
      onOpenPanel={selectPermanentTab}
      onOpenBrowser={showBrowserTab ? addBrowserFromMenu : undefined}
      onOpenChromeBrowser={chromeBrowserAllowed ? () => openNewChromeTab() : undefined}
      chromeBrowserLabel={toolStripRendered && !showBrowserTab ? "Browser" : CHROME_BROWSER_LABEL}
      chromeBrowserDisabled={chromeDrawing}
      onOpen={noteMenuOrigin}
      onOpenSideChat={onNewSideChat}
      extraItems={spaceRail.newItems}
      onOpenTerminal={openTerminalTab}
      onCreateStart={onShellCreateStart}
      onCreateError={onShellCreateFailed}
      liveness={liveness}
      menuAlign={menuAlign}
      readOnly={!canMutateWorkspace}
    />
  );
  const shortcutFor = (tab: RightRailTab) => {
    const index = visiblePermanentTabs.findIndex((candidate) => candidate === tab);
    return index === -1 ? undefined : String(index + 1);
  };
  const selectPermanentTab = (tab: RightRailTab) => {
    // Files, Changes and Pull Requests need the session's host, so picking one wakes
    // an asleep sandbox.
    if ((tab === "files" || tab === "changes" || tab === "github") && conversationId) {
      requestSandboxWake(conversationId);
    }
    onRightRailTabChange(tab);
  };
  const availableShellKeys = [
    ...new Set([...openTerminals, ...terminals.map(terminalTabKey)]),
  ].filter((key) => !isAgentTerminalKey(key));
  // The classic viewer shares one selection across tools. Keep the other tools' resources
  // while they are hidden, but forget them on a session switch or a return to the file list.
  const lastResources = useRef<{
    conversationId: string;
    files?: string;
    changes?: string;
    shell?: string;
    sideChat?: string;
    subagent?: string;
  }>({ conversationId });
  useEffect(() => {
    if (lastResources.current.conversationId !== conversationId) {
      lastResources.current = { conversationId };
    }
    const resources = lastResources.current;
    if (selectedTerminalKey !== null) {
      if (!isAgentTerminalKey(selectedTerminalKey)) resources.shell = selectedTerminalKey;
    } else if (selectedFilePath !== null) {
      resources[rightRailTab === "changes" ? "changes" : "files"] = selectedFilePath;
    } else if (rightRailTab === "files" || rightRailTab === "changes") {
      resources[rightRailTab] = undefined;
    }
    if (sideChats.selected !== null && subagentSessionIdFromTab(sideChats.selected) === null) {
      resources.sideChat = sideChats.selected;
    }
    if (rightRailTab === "subagents") {
      resources.subagent = undefined;
    } else if (
      rightRailTab === "sidechat" &&
      sideChats.selected !== null &&
      subagentSessionIdFromTab(sideChats.selected) !== null
    ) {
      resources.subagent = sideChats.selected;
    }
    if (resources.files && !openFiles.includes(resources.files)) delete resources.files;
    if (resources.changes && !openFiles.includes(resources.changes)) delete resources.changes;
  }, [
    conversationId,
    openFiles,
    rightRailTab,
    selectedFilePath,
    selectedTerminalKey,
    sideChats.selected,
  ]);
  const reusableShellKeys = availableShellKeys.filter(
    (key) =>
      !closingTerminalKeys.includes(key) &&
      terminals.some((terminal) => terminal.running && terminalTabKey(terminal) === key),
  );
  const reusableShellKey = reusableShellKeys[0];
  const defaultShell = resolveDefaultShell(sessionAgent?.terminals ?? []);
  const canCreateShell = defaultShell !== null && isEditorLevel(permissionLevel);
  const shellDisabled =
    reusableShellKey === undefined &&
    (!canCreateShell ||
      terminalsLoading ||
      terminalsFetching === true ||
      createTerminal.isPending ||
      shellConnectState(liveness) === "offline");
  const existingSideChat =
    sideChats.selected !== null && subagentSessionIdFromTab(sideChats.selected) === null
      ? sideChats.selected
      : sideChats.tabs.find((id) => subagentSessionIdFromTab(id) === null);
  const fixedTools: WorkspacePanelTab[] = [
    ...availablePanels,
    ...(showContentSearch && showFilesPanel ? ["content-search" as const] : []),
  ];
  const tabAriaShortcut = (tab: RightRailTab) => {
    const digit = shortcutFor(tab);
    return digit === undefined ? undefined : workspaceTabAriaShortcut(digit);
  };
  const tabPresentation = (tab: WorkspacePanelTab) =>
    workspacePanelTabPresentation(WORKSPACE_PANEL_TABS[tab], {
      pending,
      showFilesPanel,
      showGithubTab,
      showTasksTab,
      showContentSearch,
      changedCount,
      agentCount,
      subagentsWorking,
      digit: shortcutFor(tab),
      digitAriaShortcut: tabAriaShortcut(tab),
    });
  const sessionTools: SessionTool[] = [
    ...fixedTools.map((tab) => {
      const { label, icon: Icon } = WORKSPACE_PANEL_TABS[tab];
      const presentation = tabPresentation(tab);
      return {
        id: tab,
        label,
        icon: <Icon className="size-4" />,
        disabled: pending,
        ariaKeyShortcuts: presentation?.ariaKeyShortcuts,
        tooltipShortcut: presentation?.tooltipShortcut,
        badge: presentation?.badge?.text,
      };
    }),
    ...(showBrowserTab
      ? [
          {
            id: "browser",
            label: "Browser",
            icon: <GlobeIcon className="size-4" />,
            disabled: pending,
          },
        ]
      : []),
    ...(chromeBrowserAllowed
      ? [
          {
            id: "chrome-browser",
            label: showBrowserTab ? CHROME_BROWSER_LABEL : "Browser",
            icon: <MonitorPlayIcon className="size-4" />,
            disabled: pending,
          },
        ]
      : []),
    ...(availableShellKeys.length > 0 || canCreateShell
      ? [
          {
            id: "shell",
            label: "Shell",
            icon: <TerminalIcon className="size-4" />,
            disabled: pending || shellDisabled,
          },
        ]
      : []),
    ...(existingSideChat !== undefined || onNewSideChat
      ? [
          {
            id: "sidechat",
            label: "Side chat",
            icon: <MessagesSquareIcon className="size-4" />,
            disabled:
              pending ||
              (existingSideChat === undefined && discoverSideChats && savedSideChatsLoading),
          },
        ]
      : []),
  ];
  const selectSessionTool = (id: string, menu?: MenuCloseHandOff) => {
    if (!sessionTools.some((tool) => tool.id === id && !tool.disabled)) return;
    if (id === "browser" && showBrowserTab) {
      const tabId = browsers.selected ?? browsers.tabs[0];
      if (tabId === undefined) {
        addBrowser();
        return;
      }
      browsers.select(tabId);
      onRightRailTabChange("browser");
    } else if (id === "chrome-browser") {
      openChromeBrowser();
      return;
    } else if (id === "shell") {
      if (reusableShellKey !== undefined) {
        const previous = lastResources.current.shell;
        openTerminalTab(
          previous && reusableShellKeys.includes(previous) ? previous : reusableShellKey,
        );
      } else if (canCreateShell && defaultShell !== null) {
        onShellCreateStart?.();
        createTerminal.launch(defaultShell, {
          onOpen: (info) => openTerminalTab(terminalTabKey(info)),
          onError: (_error, opened) => onShellCreateFailed?.(opened),
        });
      }
    } else if (id === "sidechat") {
      if (existingSideChat !== undefined) {
        const previous = lastResources.current.sideChat;
        sideChats.select(
          previous && sideChats.tabs.includes(previous) ? previous : existingSideChat,
        );
        onRightRailTabChange("sidechat");
      } else {
        onNewSideChat?.(menu);
      }
    } else if (id === "subagents") {
      const previous = lastResources.current.subagent;
      if (activeSessionToolId !== "subagents" && previous && sideChats.tabs.includes(previous)) {
        sideChats.select(previous);
        onRightRailTabChange("sidechat");
      } else {
        selectPermanentTab("subagents");
      }
    } else if (id === "content-search") {
      selectPermanentTab("content-search");
      setContentSearchFocusSession(conversationId);
    } else {
      const tab = availablePanels.find((panel) => panel === id);
      if (tab === undefined) return;
      const previous =
        tab === "files" || tab === "changes" ? lastResources.current[tab] : undefined;
      if (previous !== selectedFilePath || rightRailTab !== tab) {
        const path = previous && openFiles.includes(previous) ? previous : null;
        leaveFileRef.current(path, () => {
          selectPermanentTab(tab);
          if (path !== null) openFileViewer(path);
          onReveal?.();
        });
        return;
      }
      // Reopening on the same file skips the viewer, so its address needs restoring.
      if (selectedFilePath !== null) onRestoreFileUrl?.();
    }
    onReveal?.();
  };
  const activeSessionTool =
    selectedTerminalKey !== null
      ? "shell"
      : selectedFilePath !== null
        ? rightRailTab === "changes"
          ? "changes"
          : "files"
        : sideChatSelected && subagentSessionIdFromTab(sideChats.selected ?? "") !== null
          ? "subagents"
          : rightRailTab;
  const activeSessionToolId =
    open &&
    !inert &&
    !masked &&
    (maximized || width > 0) &&
    sessionTools.some((tool) => tool.id === activeSessionTool)
      ? activeSessionTool
      : null;
  // The strip header leads back to the tool's list from a file opened in Files or Changes.
  const overviewTool =
    toolStripRendered &&
    !pending &&
    selectedFilePath !== null &&
    (activeSessionTool === "files" || activeSessionTool === "changes") &&
    availablePanels.includes(activeSessionTool)
      ? activeSessionTool
      : null;
  const OverviewIcon = overviewTool === null ? null : WORKSPACE_PANEL_TABS[overviewTool].icon;
  const overviewLabel = overviewTool === "changes" ? "Changed files" : "File tree";
  const showToolOverview = (tab: "files" | "changes") =>
    leaveFileRef.current(null, () => {
      // Picking another tab also clears the file; either way its tab stays open.
      if (rightRailTab === tab) onShowScopeView();
      else selectPermanentTab(tab);
    });
  const headerPanelTabs = toolStripRendered ? [] : visibleOpenPanels;
  const headerFileTabs =
    !toolStripRendered ||
    activeSessionTool === "files" ||
    activeSessionTool === "changes" ||
    activeSessionTool === "content-search"
      ? openFiles
      : [];
  const headerTerminalTabs =
    !toolStripRendered || activeSessionTool === "shell" ? openTerminals : [];
  const headerBrowserTabs =
    showBrowserTab && (!toolStripRendered || activeSessionTool === "browser") ? browsers.tabs : [];
  const headerChromeTabs =
    !toolStripRendered || activeSessionTool === "chrome-browser" ? chromeRailTabs : [];
  const headerSideChatTabs = toolStripRendered
    ? sideChats.tabs.filter((id) =>
        subagentSessionIdFromTab(id) === null
          ? activeSessionTool === "sidechat"
          : activeSessionTool === "subagents",
      )
    : sideChats.tabs;
  const showSpaceTabs = !toolStripRendered || spaceSelected;
  const openTabCount =
    headerPanelTabs.length +
    headerFileTabs.length +
    headerTerminalTabs.length +
    headerBrowserTabs.length +
    headerChromeTabs.length +
    headerSideChatTabs.length +
    (showSpaceTabs ? spaceRail.tabs.length : 0);
  const showOpenTabs = !pending && openTabCount > 0;
  const fixedPageTitle =
    selectedTerminalKey === null && selectedFilePath === null
      ? fixedTools.find((tab) => tab === rightRailTab)
      : undefined;
  const fixedPage = fixedPageTitle === undefined ? undefined : WORKSPACE_PANEL_TABS[fixedPageTitle];
  // ⌃1–9 (Alt+1–9 off macOS) shows the Nth fixed tab from anywhere, opening the rail.
  const workspaceTabHotkeyRef = useRef<(index: number) => boolean>(() => false);
  workspaceTabHotkeyRef.current = (index) => {
    const tab = visiblePermanentTabs[index];
    if (!tab || pending || !keyboardTarget) return false;
    selectPermanentTab(tab);
    onReveal?.();
    return true;
  };
  useWorkspaceTabHotkeys(workspaceTabHotkeyRef);
  const browserFallbackTab = visibleOpenPanels.at(-1) ?? visiblePermanentTabs[0] ?? null;
  useEffect(() => {
    if (
      ((rightRailTab === "browser" && browsers.selected === null) ||
        (rightRailTab === "chrome-browser" && !chromeBrowserTabShown && !chromeBrowserWaiting) ||
        (rightRailTab === "sidechat" && sideChats.selected === null) ||
        // A saved space tab waits for the session's spaces: a failed load leaves them unknown, and
        // the tab is kept until a later load says whether it is gone.
        (rightRailTab === "space" &&
          spaceRail.selected === null &&
          spaceRail.listKnown &&
          !spaceRail.loading)) &&
      selectedFilePath === null &&
      selectedTerminalKey === null
    ) {
      onRightRailTabChange(browserFallbackTab);
    }
  }, [
    rightRailTab,
    browsers.selected,
    chromeBrowserTabShown,
    chromeBrowserWaiting,
    sideChats.selected,
    spaceRail.selected,
    spaceRail.listKnown,
    spaceRail.loading,
    selectedFilePath,
    selectedTerminalKey,
    browserFallbackTab,
    onRightRailTabChange,
  ]);
  // Whether the picker's current interaction came from the pointer or the
  // keyboard; decides whether closing it hands focus back to the trigger.
  const pickerInputRef = useRef<"pointer" | "keyboard">("keyboard");
  const markPickerPointer = useCallback(() => {
    pickerInputRef.current = "pointer";
  }, []);
  const markPickerKeyboard = useCallback(() => {
    pickerInputRef.current = "keyboard";
  }, []);
  const panelOptions = [
    ...[...visiblePermanentTabs, ...visibleOpenPanels].map((tab) => ({
      key: tab,
      label: WORKSPACE_PANEL_TABS[tab].label,
      active:
        selectedFilePath === null &&
        selectedTerminalKey === null &&
        !browserSelected &&
        !sideChatSelected &&
        rightRailTab === tab,
      select: () => selectPermanentTab(tab),
      disabled: false,
    })),
    ...openFiles.map((path) => ({
      key: `file:${path}`,
      label: path,
      active: selectedFilePath === path,
      select: () => openFileViewer(path),
      disabled: false,
    })),
    ...openTerminals.map((key) => ({
      key,
      label: terminalLabelFor(key),
      active: selectedTerminalKey === key,
      select: () => openTerminalTab(key),
      disabled: closingTerminalKeys.includes(key),
    })),
    ...(showBrowserTab ? browsers.tabs : []).map((tabId, index) => ({
      key: `browser:${tabId}`,
      label: browsers.labelFor(tabId, index),
      active: browserSelected && browsers.selected === tabId,
      select: () => {
        browsers.select(tabId);
        onRightRailTabChange("browser");
      },
      disabled: false,
    })),
    ...chromeRailTabs.map((tab) => ({
      key: tab.key,
      label: tab.label,
      active: chromeRailTabActive(tab),
      select: () => showChromeTab(tab),
      disabled: chromeTabHeld(tab),
    })),
    ...sideChats.tabs.map((childId) => ({
      key: `sidechat:${childId}`,
      label: chatTabLabels[childId] ?? childId,
      active: sideChatSelected && sideChats.selected === childId,
      select: () => {
        sideChats.select(childId);
        onRightRailTabChange("sidechat");
      },
      disabled: false,
    })),
    ...spaceRail.tabs.map((tab) => ({
      key: `space:${tab.key}`,
      label: tab.label,
      active: spaceSelected && spaceRail.selected === tab.key,
      select: () => spaceRail.select(tab.key),
      disabled: false,
    })),
  ];
  const renderTabTrigger = (tab: WorkspacePanelTab) => {
    const presentation = tabPresentation(tab);
    if (presentation === null) return null;
    const { label, icon: Icon, badge } = presentation;
    return (
      <WorkspaceTabTooltip key={tab} label={label} shortcut={presentation.tooltipShortcut}>
        <TabsTrigger
          value={tab}
          aria-label={presentation.ariaLabel}
          aria-keyshortcuts={presentation.ariaKeyShortcuts}
          data-workspace-tab={tab}
          disabled={pending}
          className="size-6 shrink-0 p-0 hover:border-1 hover:border-muted rounded-md!"
        >
          <Icon />
          <span className="sr-only">{label}</span>
          {badge && <span className={badge.className}>{badge.text}</span>}
        </TabsTrigger>
      </WorkspaceTabTooltip>
    );
  };
  // The selected tab's view, beneath any open file or shell tab.
  const scopeView = activeView.scope;
  const frontTerminalKey = activeView.terminalKey;
  const frontFilePath = activeView.filePath;
  const fileViewerInFront = !pending && frontTerminalKey === null && frontFilePath !== null;
  // Stays mounted behind a file or shell to keep tree expansion, listing and scroll.
  const filesPanelMounted = showFilesPanel && !pending && scopeView === "files";
  const filesPanelActive = filesPanelMounted && !terminalShown && selectedFilePath === null;
  // Desktop Close (⌘W / Ctrl+W) while the rail, or its embedded browser view,
  // has focus: close the tab on screen, or hide the rail on a fixed page.
  // Otherwise AppShell's handler leaves the session.
  useDesktopCommand(
    "close",
    (event) => {
      const browserFocused =
        event.browserViewId !== null && event.browserViewId === browsers.viewId;
      const focus = document.activeElement;
      const stripFocused = event.browserViewId === null && open && toolStripHost?.contains(focus);
      if (!browserFocused && !railRef.current?.contains(focus) && !stripFocused) return false;
      if (pending) return true;
      // Like the tab strip, a page counts as selected only with no shell selected.
      const openPanel =
        selectedTerminalKey === null
          ? visibleOpenPanels.find((tab) => tab === rightRailTab)
          : undefined;
      if (terminalShown && selectedTerminalKey !== null) {
        // Viewers can't close shells; the tab shows no close button for them either.
        if (!isEditorLevel(permissionLevel)) return true;
        // A terminal already closing gets no second request.
        if (!closingTerminalKeys.includes(selectedTerminalKey)) closeTerminal(selectedTerminalKey);
      } else if (selectedFilePath !== null) {
        handleCloseTab();
      } else if (scopeView === "sidechat" && sideChats.selected !== null) {
        void closeSideChat(sideChats.selected);
      } else if (scopeView === "space" && spaceRail.selected !== null) {
        closeSpace(spaceRail.selected);
      } else if (scopeView === "browser" && browsers.selected !== null) {
        void closeBrowserTab(browsers.selected);
      } else if (scopeView === "chrome-browser") {
        const shown = chromeRailTabs.find(chromeRailTabActive);
        if (shown) closeChromeRailTab(shown);
      } else if (openPanel !== undefined) {
        closePanel(openPanel);
      } else if (onHide) {
        onHide();
        return true;
      } else {
        return false;
      }
      // Keep focus in the rail, so the next Close closes the tab shown next.
      railContentRef.current?.focus({ preventScroll: true });
      return true;
    },
    { priority: 10 },
  );
  // Back to the tab, and the focus, that a just-opened browser tab came from.
  const returnFrom = ({ railTab, railOpen, focus }: ReturnPoint) => {
    returnPointRef.current = null;
    if (railTab !== null && openTerminals.includes(railTab)) {
      // A shell takes focus when shown; only let it if focus was in the rail.
      openTerminalTab(railTab, { focus: focus !== null && "rail" in focus });
    } else {
      panelOptions.find((option) => option.key === railTab)?.select();
    }
    if (!railOpen) onHide?.();
    if (focus && "element" in focus) {
      if (focus.element.isConnected) focus.element.focus();
    } else if (focus && "browser" in focus && railTab?.startsWith("browser:")) {
      const tabId = railTab.slice("browser:".length);
      setBrowserFocus({ viewId: browserViewId(conversationId, tabId), target: focus.browser });
    }
  };
  returnFromRef.current = returnFrom;
  useEffect(() => {
    const point = returnPointRef.current;
    if (!point) return;
    if (browserSelected && browsers.selected === point.tabId) point.shown = true;
    // Closing the tab also moves the selection; only a switch while it's open forgets.
    else if (point.shown && browsers.tabs.includes(point.tabId)) returnPointRef.current = null;
  });
  // Desktop ⇧⌘[ / ⇧⌘] step through the tabs in strip order; ⇧⌘T reopens the last closed one.
  // Leaves the file on screen, if any, once its viewer allows it (it confirms unsaved
  // edits). A ref, so a reopen that finishes later asks about the file shown by then.
  const leaveFileRef = useRef<(path: string | null, commit: () => void) => void>((_path, commit) =>
    commit(),
  );
  leaveFileRef.current = (path, commit) => {
    if (selectedFilePath !== null && guardFileNavigation) {
      guardFileNavigation(path, undefined, commit);
    } else {
      commit();
    }
  };
  const showAdjacentTab = (step: -1 | 1) => {
    const options = panelOptions.filter((option) => !option.disabled);
    const index = options.findIndex((option) => option.active);
    const target =
      index === -1 && step === -1 ? options.at(-1) : options.at((index + step) % options.length);
    if (!target) return;
    const show = () => {
      target.select();
      onReveal?.();
    };
    // Opening a file asks about the one on screen itself; any other tab replaces it here.
    if (target.key.startsWith("file:")) show();
    else leaveFileRef.current(null, show);
  };
  // Tabs that "Close other tabs" and "Close all tabs" close, in strip order. Shells
  // kill their processes, so they close together after one confirmation.
  const canCloseShells = isEditorLevel(permissionLevel);
  const bulkClosableTabs: {
    key: string;
    closeNow: () => void;
    shell?: true;
  }[] = [
    ...visibleOpenPanels.map((tab) => ({
      key: tab,
      closeNow: () => closePanel(tab),
    })),
    ...openFiles.map((path) => ({
      key: `file:${path}`,
      closeNow: () => closeFileNow(path),
    })),
    // A confirmed shell close stays recorded until its tab leaves, so a slow kill isn't
    // requested again.
    ...(canCloseShells ? openTerminals : [])
      .filter((key) => !closingTerminalKeys.includes(key) && !closeIntentsRef.current.has(key))
      .map((key) => ({ key, closeNow: () => {}, shell: true as const })),
    ...(showBrowserTab ? browsers.tabs : []).map((tabId) => ({
      key: `browser:${tabId}`,
      closeNow: () => void closeBrowserTab(tabId),
    })),
    ...(chromeDrawing ? [] : chromeRailTabs).map((tab) => ({
      key: tab.key,
      closeNow: () => closeChromeRailTab(tab),
    })),
    ...sideChats.tabs.map((childId) => ({
      key: `sidechat:${childId}`,
      closeNow: () => void closeSideChat(childId),
    })),
    ...(spaceRail.canClose ? spaceRail.tabs : []).map((tab) => ({
      key: `space:${tab.key}`,
      closeNow: () => closeSpace(tab.key),
    })),
  ];
  // The tab a bulk close keeps, selected once the closed tabs (and any file viewer among
  // them) have left the screen, so opening it doesn't ask about the closed file again.
  const [pendingSelectKey, setPendingSelectKey] = useState<string | null>(null);
  const panelOptionsRef = useRef(panelOptions);
  panelOptionsRef.current = panelOptions;
  useEffect(() => {
    if (pendingSelectKey === null) return;
    setPendingSelectKey(null);
    const option = panelOptionsRef.current.find((candidate) => candidate.key === pendingSelectKey);
    if (option && !option.active) option.select();
  }, [pendingSelectKey]);
  // Closes every bulk-closable tab except `keepKey`, which is then shown.
  const closeTabsExcept = (keepKey: string | null) => {
    const closing = bulkClosableTabs.filter((tab) => tab.key !== keepKey);
    if (closing.length === 0) return;
    const commit = () => {
      const shellKeys: string[] = [];
      for (const tab of closing) {
        if (tab.shell) shellKeys.push(tab.key);
        else tab.closeNow();
      }
      if (shellKeys.length > 0) onCloseTerminals(shellKeys, shellCloseCallbacks(shellKeys));
      setPendingSelectKey(keepKey);
    };
    // The file on screen confirms unsaved edits once for the whole batch.
    const closesShownFile =
      selectedFilePath !== null && closing.some((tab) => tab.key === `file:${selectedFilePath}`);
    if (closesShownFile) leaveFileRef.current(null, commit);
    else commit();
  };
  const closeActionsFor = (key: string): OpenTabCloseActions => ({
    closeOthers: bulkClosableTabs.some((tab) => tab.key !== key)
      ? () => closeTabsExcept(key)
      : undefined,
    closeAll: bulkClosableTabs.length > 0 ? () => closeTabsExcept(null) : undefined,
  });
  const activeTabKey = panelOptions.find((option) => option.active)?.key ?? null;
  // The session and what its rail shows, apart from the browser tab a reopen selects itself.
  const railView = [
    conversationId,
    rightRailTab,
    selectedFilePath,
    selectedTerminalKey,
    sideChats.selected,
  ].join("\n");
  // Counts changes to it, so picking another tab and coming back still counts as a pick.
  const railViewRef = useRef({ view: railView, changes: 0 });
  if (railViewRef.current.view !== railView) {
    railViewRef.current = { view: railView, changes: railViewRef.current.changes + 1 };
  }
  const reopenCountRef = useRef(0);
  // The latest reopen that brought the rail to its browser tab.
  const shownReopenRef = useRef(0);
  // A reopen that finishes after this panel unmounted leaves the next session's rail alone.
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  // Reopens a closed browser tab at its page; the history entry goes once the view opens.
  const reopenBrowserTab = (closed: ClosedTab, url: string, reopenId: number) => {
    const history = closedTabsBySession.get(conversationId) ?? [];
    if (!history.includes(closed) || reopeningTabs.has(closed)) return;
    reopeningTabs.add(closed);
    const changesBefore = railViewRef.current.changes;
    // Anything the user shows in the rail meanwhile (a file, even one closed again) keeps
    // the reopened tab in the background.
    const railUnchanged = () => mountedRef.current && railViewRef.current.changes === changesBefore;
    void browsers.reopen(url, { mayShow: railUnchanged }).then(({ ok, error }) => {
      reopeningTabs.delete(closed);
      if (!ok) {
        // It stays in the history so the next Reopen Closed Tab can try again.
        toast.error(`Couldn't reopen the browser tab${error ? `: ${error}` : "."}`);
        return;
      }
      const current = closedTabsBySession.get(conversationId) ?? [];
      if (current.includes(closed)) current.splice(current.indexOf(closed), 1);
      // A tab picked while the page loaded, or a later reopen already shown, keeps the
      // rail where it is. A later reopen that failed doesn't.
      const showable = () => reopenId > shownReopenRef.current && railUnchanged();
      if (!showable()) return;
      // A file opened while the page loaded asks again before the rail leaves it.
      leaveFileRef.current(null, () => {
        if (!showable()) return;
        shownReopenRef.current = reopenId;
        onRightRailTabChange("browser");
      });
    });
    onReveal?.();
  };
  // Reopens a closed Chrome tab at its page; the history entry goes once the host opens it.
  const reopenChromeTab = (closed: ClosedTab & { kind: "chrome-browser" }) => {
    const history = closedTabsBySession.get(conversationId) ?? [];
    // Kept for when Draw closes: a reopened tab would take its page's place.
    if (chromeDrawing || !history.includes(closed) || reopeningTabs.has(closed)) return;
    reopeningTabs.add(closed);
    // A page the address bar couldn't open again reopens as a blank tab.
    openNewChromeTab(navigableStartUrl(closed.url ?? "") ?? undefined, (result) => {
      reopeningTabs.delete(closed);
      if (result.ok) {
        forgetClosedTab(conversationId, closed);
      } else if (result.reason === "unsupported") {
        toast.error("This session's host can't reopen Chrome tabs.");
      } else if (result.reason === "failed") {
        toast.error("Couldn't reopen the Chrome tab.");
      }
    });
  };
  const reopenClosedTab = () => {
    const closedTabs = closedTabsBySession.get(conversationId) ?? [];
    const index = closedTabs.findLastIndex((tab) => !reopeningTabs.has(tab));
    const closed = closedTabs[index];
    if (!closed) return;
    const reopenId = ++reopenCountRef.current;
    if (closed.kind === "browser" && closed.url !== undefined) {
      const { url } = closed;
      // Ask about the file on screen first, so keeping its edits reopens nothing.
      leaveFileRef.current(null, () => reopenBrowserTab(closed, url, reopenId));
      return;
    }
    if (closed.kind === "chrome-browser") {
      leaveFileRef.current(null, () => reopenChromeTab(closed));
      return;
    }
    // The tab leaves the history only once it reopens; keeping a file's edits keeps it there.
    leaveFileRef.current(closed.kind === "file" ? closed.path : null, () => {
      const current = closedTabsBySession.get(conversationId) ?? [];
      if (!current.includes(closed)) return;
      current.splice(current.indexOf(closed), 1);
      // This reopen is shown now, so an earlier browser reopen still loading stays behind it.
      shownReopenRef.current = reopenId;
      if (closed.kind === "file") openFileViewer(closed.path);
      else if (closed.kind === "panel") selectPermanentTab(closed.tab);
      else {
        browsers.add();
        onRightRailTabChange("browser");
      }
      onReveal?.();
    });
  };
  const tabCommandsActive = !pending && !contained;
  useDesktopCommand("previous-tab", tabCommandsActive ? () => showAdjacentTab(-1) : null);
  useDesktopCommand("next-tab", tabCommandsActive ? () => showAdjacentTab(1) : null);
  useDesktopCommand("reopen-closed-tab", tabCommandsActive ? reopenClosedTab : null);
  const rail = (
    <aside
      aria-label="Workspace"
      ref={railInertRef}
      aria-hidden={!open}
      tabIndex={-1}
      // The resize hook can starve the rail to width 0 while it stays mounted;
      // marking it collapsed keeps index.css's safe-area padding off it so a
      // zero-width rail can't paint a ghost bg-card strip on native shells.
      data-collapsed={width === 0 || undefined}
      // Full-height desktop surface flush to the window edge, separated from
      // the main content by a left divider — no outer margin, rounding, or
      // shadow (mirrors the left sidebar). AppShell reserves the panel width
      // from ChatHeader, so the pane extends to the top without sitting under
      // the existing session action cluster.
      // ``@container/rail`` makes the rail a named container-query context so
      // the tab strip can switch scroll behavior on the rail's own width
      // (see the strip below) without a JS width listener.
      //
      // Maximized: break out of the flex row and stretch across the content
      // region (absolute inset-0) so the rail owns the full width, keeping the
      // same flush/bordered styling — only the width changes. The resize
      // handle is suppressed in that state — there's no neighbor to resize
      // against.
      data-maximized={maximized || undefined}
      data-state={open ? "open" : "closed"}
      data-animate-visibility={animateVisibility || undefined}
      data-resizing={resizing || undefined}
      className={cn(
        "workspace-panel-motion @container/rail relative z-40 hidden md:flex md:min-h-0 md:flex-col md:overflow-hidden md:border-l md:border-border md:bg-card",
        maximized ? "md:absolute md:inset-0" : "md:shrink-0",
        // A full screen space meets the window's edge with the sidebar closed.
        spaceFullScreen && !sidebarOpen && "md:border-l-0",
        contained &&
          "flex min-h-0 flex-col overflow-hidden border-l border-border bg-card shrink-0",
        contained && maximized && "absolute inset-0",
      )}
      // Width is fixed by the resize handle normally; maximized ignores it and
      // stretches to the absolute inset instead. The width doubles as the
      // reservation index.css caps the rail's lateral safe-area insets to.
      style={
        maximized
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
        style={{ width: maximized ? "100%" : width }}
      >
        {/* Left-edge horizontal resize handle — suppressed while maximized. */}
        {!maximized && <WorkspaceRailEdgeHandle handleProps={handleProps} pending={pending} />}
        {/* The default nav tab comes first; the remaining tabs keep their relative order. */}
        {/* Narrow rails use the picker for fixed panels, leaving room for open tabs. */}
        <div
          ref={tabListRef}
          role="toolbar"
          aria-label="Workspace tabs"
          tabIndex={-1}
          className={cn(
            "workspace-tab-strip flex shrink-0 items-center overflow-x-hidden border-b border-border px-2",
            toolStripRendered ? "h-12 [&>[data-workspace-tabs-viewport]]:min-w-12" : "py-3",
          )}
        >
          {toolStripRendered && !spaceFullScreen && fixedPage && (
            <h2 className="flex min-w-0 max-w-[40%] shrink-0 items-center gap-2 pr-2 pl-1 text-ui font-medium">
              <fixedPage.icon
                aria-hidden="true"
                className="size-4 shrink-0 text-muted-foreground"
              />
              <span className="truncate">{fixedPage.label}</span>
            </h2>
          )}
          {!spaceFullScreen && overviewTool !== null && OverviewIcon !== null && (
            <>
              <WorkspaceTabTooltip label={overviewLabel}>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  className="size-6 shrink-0"
                  aria-label={overviewLabel}
                  onClick={() => showToolOverview(overviewTool)}
                >
                  <OverviewIcon className="size-4" />
                </Button>
              </WorkspaceTabTooltip>
              <div
                aria-hidden
                className="mx-2 h-[14px] w-px shrink-0 self-center bg-border-strong"
              />
            </>
          )}
          {!toolStripRendered && !spaceFullScreen && visiblePermanentTabs.length > 0 && (
            <Tabs
              className={cn("shrink-0", showOpenTabs && "@max-[400px]/rail:hidden")}
              // Soft tabs own their highlight. A vanished shell falls back to a
              // fixed page, so only live shell selections suppress its highlight.
              value={
                pending
                  ? "__pending__"
                  : selectedFilePath !== null ||
                      browserSelected ||
                      sideChatSelected ||
                      spaceSelected ||
                      terminalShown
                    ? "__tab__"
                    : (rightRailTab ?? "__empty__")
              }
              onValueChange={(value) => selectPermanentTab(value as RightRailTab)}
              componentId="chat.right_rail.tabs"
            >
              <TabsList variant="pill" className="gap-1">
                {visiblePermanentTabs.map(renderTabTrigger)}
              </TabsList>
            </Tabs>
          )}
          {/* The divider follows the fixed panel icons' visibility. */}
          {!toolStripRendered && !spaceFullScreen && visiblePermanentTabs.length > 0 && (
            <div
              aria-hidden
              className={cn(
                "mx-2 h-[14px] w-px shrink-0 self-center bg-border-strong",
                showOpenTabs && "@max-[400px]/rail:hidden",
              )}
            />
          )}
          {!spaceFullScreen && showOpenTabs && (
            <>
              {/* Open tabs fill the space before the pinned trailing controls. */}
              <WorkspaceTabsScroller tabCount={openTabCount}>
                {headerPanelTabs.map((tab) => {
                  const { label, icon } = WORKSPACE_PANEL_TABS[tab];
                  const active =
                    rightRailTab === tab &&
                    selectedFilePath === null &&
                    selectedTerminalKey === null;
                  return (
                    <OpenTab
                      key={tab}
                      label={label}
                      icon={icon}
                      active={active}
                      tabRef={active ? activePanelRef : undefined}
                      onSelect={() => selectPermanentTab(tab)}
                      onClose={() => closePanel(tab)}
                      closeActions={closeActionsFor(tab)}
                    />
                  );
                })}
                <FileTabsStrip
                  openFiles={headerFileTabs}
                  activeFilePath={selectedFilePath}
                  onFileSelect={openFileViewer}
                  onCloseFile={closeFile}
                  closeActionsFor={closeActionsFor}
                />
                <TerminalTabsStrip
                  openTerminals={headerTerminalTabs}
                  activeTerminalKey={selectedTerminalKey}
                  closingKeys={closingTerminalKeys}
                  canClose={isEditorLevel(permissionLevel)}
                  labelFor={terminalLabelFor}
                  onSelect={openTerminalTab}
                  onClose={closeTerminal}
                  closeActionsFor={closeActionsFor}
                />
                {headerBrowserTabs.map((tabId, index) => {
                  const active = browserSelected && browsers.selected === tabId;
                  return (
                    <OpenTab
                      key={tabId}
                      label={browsers.labelFor(tabId, index)}
                      icon={GlobeIcon}
                      active={active}
                      tabRef={active ? activeBrowserRef : undefined}
                      labelClassName="max-w-44"
                      onSelect={() => {
                        browsers.select(tabId);
                        onRightRailTabChange("browser");
                      }}
                      onClose={() => void closeBrowserTab(tabId)}
                      closeActions={closeActionsFor(`browser:${tabId}`)}
                    />
                  );
                })}
                {headerChromeTabs.map((tab) => {
                  const active = chromeRailTabActive(tab);
                  return (
                    <OpenTab
                      key={tab.key}
                      label={tab.label}
                      icon={MonitorPlayIcon}
                      active={active}
                      tabRef={active ? activeBrowserRef : undefined}
                      labelClassName="max-w-44"
                      onSelect={() => showChromeTab(tab)}
                      onClose={() => closeChromeRailTab(tab)}
                      closeActions={closeActionsFor(tab.key)}
                      selectDisabled={chromeTabHeld(tab)}
                      closeDisabled={chromeDrawing}
                    />
                  );
                })}
                {headerSideChatTabs.map((childId) => {
                  const active = sideChatSelected && sideChats.selected === childId;
                  return (
                    <OpenTab
                      key={sideChats.tabKey(childId)}
                      label={chatTabLabels[childId] ?? childId}
                      icon={
                        subagentSessionIdFromTab(childId) === null ? MessagesSquareIcon : BotIcon
                      }
                      active={active}
                      tabRef={active ? activeSideChatRef : undefined}
                      labelClassName="max-w-[16ch]"
                      onSelect={() => {
                        sideChats.select(childId);
                        onRightRailTabChange("sidechat");
                      }}
                      onClose={() => void closeSideChat(childId)}
                      onRename={renameSideChatFor(childId)}
                      onRenamingChange={(renaming) => sideChats.setRenaming(childId, renaming)}
                      closeActions={closeActionsFor(`sidechat:${childId}`)}
                    />
                  );
                })}
                {showSpaceTabs && (
                  <SpaceRailTabStrip state={spaceStripState} active={spaceSelected} />
                )}
              </WorkspaceTabsScroller>
            </>
          )}
          {/* With no open tabs, "+" sits right after the nav tabs. */}
          {!toolStripRendered &&
            !pending &&
            !spaceFullScreen &&
            !showOpenTabs &&
            newTabMenu("start")}
          {/* A full screen space fills the bar with its own controls. */}
          {spaceFullScreen && (
            <SpaceFullScreenSlot
              onToolbar={setSpaceToolbar}
              sidebarOpen={sidebarOpen}
              onOpenSidebar={onOpenSidebar}
            />
          )}
          {toolStripRendered && <WorkspacePanelHeaderSlot hostRef={setHeaderHost} />}
          {/* The picker and fullscreen toggle form the trailing control group,
            pinned right outside the scrolling viewport; "+" joins it once tabs exist. */}
          <div className="ml-auto flex shrink-0 items-center gap-1 pl-1">
            {!pending &&
              !spaceFullScreen &&
              (toolStripRendered || showOpenTabs) &&
              newTabMenu("end")}
            {!toolStripRendered && !spaceFullScreen && panelOptions.length > 0 && (
              <DropdownMenu
                onOpenChange={(isOpen) => {
                  if (isOpen) markPickerKeyboard();
                }}
              >
                <WorkspaceTabTooltip label="Select panel">
                  <DropdownMenuTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-xs"
                      className="size-6 shrink-0"
                      aria-label="Select panel"
                      disabled={pending}
                    >
                      <ChevronDownIcon className="size-4" />
                    </Button>
                  </DropdownMenuTrigger>
                </WorkspaceTabTooltip>
                <DropdownMenuContent
                  align="end"
                  className="max-w-[min(32rem,calc(100vw-2rem))]"
                  onPointerDown={markPickerPointer}
                  // A press that began on the trigger selects on release, with no
                  // pointerdown inside the menu.
                  onPointerUp={markPickerPointer}
                  onPointerDownOutside={markPickerPointer}
                  onKeyDown={markPickerKeyboard}
                  // Restoring focus after a mouse pick reopens the trigger's tooltip and
                  // leaves it hanging; keyboard picks keep Radix's focus restore.
                  onCloseAutoFocus={(event) => {
                    if (pickerInputRef.current === "pointer") event.preventDefault();
                  }}
                >
                  <SuppressBrowserView />
                  <DropdownMenuLabel>Panels</DropdownMenuLabel>
                  {panelOptions.map((option) => (
                    <DropdownMenuItem
                      key={option.key}
                      onSelect={option.select}
                      disabled={option.disabled}
                      title={option.label}
                      aria-current={option.active ? "true" : undefined}
                    >
                      <span className="min-w-0 flex-1 truncate">{option.label}</span>
                      {option.active && <CheckIcon className="size-4" aria-hidden />}
                    </DropdownMenuItem>
                  ))}
                  {bulkClosableTabs.length > 0 && (
                    <>
                      <DropdownMenuSeparator />
                      {/* With nothing shown there's no tab to keep, so "other" would mean all. */}
                      <DropdownMenuItem
                        disabled={
                          activeTabKey === null ||
                          !bulkClosableTabs.some((tab) => tab.key !== activeTabKey)
                        }
                        onSelect={() => {
                          if (activeTabKey !== null) closeTabsExcept(activeTabKey);
                        }}
                      >
                        Close other tabs
                      </DropdownMenuItem>
                      <DropdownMenuItem onSelect={() => closeTabsExcept(null)}>
                        Close all tabs
                      </DropdownMenuItem>
                    </>
                  )}
                </DropdownMenuContent>
              </DropdownMenu>
            )}
            {spaceFullScreen ? (
              // Leaving a full screen space shows its session, so the button shows the session's
              // harness, with its composer controls in a popover.
              <SpaceOpenSessionButton
                sessionId={conversationId}
                onOpenSession={onToggleMaximized}
                className="text-muted-foreground hover:text-foreground"
              />
            ) : (
              <WorkspaceTabTooltip
                label={fullScreenLabel}
                // Escape exits full screen only from a file; other tabs keep Escape for themselves.
                shortcut={fileViewerInFront && maximized && !isMobile ? [ESC_KEY] : undefined}
              >
                <Button
                  type="button"
                  variant="ghost"
                  aria-label={fullScreenLabel}
                  aria-pressed={maximized}
                  onClick={
                    spaceSelected && !maximized && onMaximizeKeepingSidebar
                      ? onMaximizeKeepingSidebar
                      : onToggleMaximized
                  }
                  disabled={pending}
                  size="icon-xs"
                  className="flex size-6 text-muted-foreground hover:text-foreground"
                >
                  {maximized ? (
                    <MinimizeIcon className="size-4" />
                  ) : (
                    <MaximizeIcon className="size-4" />
                  )}
                </Button>
              </WorkspaceTabTooltip>
            )}
            {/* A full screen space leaves closing to the header's toggle, which the tool strip hides. */}
            {onHide && (!spaceFullScreen || toolStripRendered) && (
              <WorkspacePanelCloseButton onClose={onHide} />
            )}
          </div>
        </div>
        {/* Single content slot: an open shell or file tab, else the selected tab's view. */}
        <div
          ref={railContentRef}
          data-workspace-panel-content
          // A click on any part of a tab focuses the rail, so Close (⌘W) closes that tab.
          tabIndex={-1}
          className="relative flex min-h-0 flex-1 flex-col overflow-hidden focus:outline-none"
        >
          <RenderErrorBoundary
            name="this workspace pane"
            resetKey={JSON.stringify([
              conversationId,
              rightRailTab,
              frontFilePath,
              frontTerminalKey,
              sideChats.selected,
              browsers.viewId,
              spaceRail.selected,
            ])}
          >
            {/* Phones use AppShell's drawer instead; one mounted panel keeps the input state single-owner. */}
            {showContentSearch && showFilesPanel && !pending && !isMobile && (
              <div
                className={cn(
                  "min-h-0 flex-1 flex-col",
                  rightRailTab === "content-search" && selectedFilePath === null && !terminalShown
                    ? "flex"
                    : "hidden",
                )}
              >
                <RenderErrorBoundary
                  name="this workspace pane"
                  resetKey={JSON.stringify([conversationId, rightRailTab === "content-search"])}
                >
                  <WorkspacePanelHeaderContext.Provider
                    value={
                      scopeView === "content-search" && frontFilePath === null && !terminalShown
                        ? panelHeader
                        : null
                    }
                  >
                    <ContentSearchPanel
                      inputRef={contentSearchInputRef}
                      key={conversationId}
                      conversationId={conversationId}
                      onFileSelect={openFileViewer}
                    />
                  </WorkspacePanelHeaderContext.Provider>
                </RenderErrorBoundary>
              </div>
            )}
            {filesPanelMounted && (
              <div
                className={cn(
                  "flex min-h-0 flex-1 flex-col",
                  // Not display:none: hidden rows would measure 0px and collapse
                  // the virtualized tree's height, losing its scroll position.
                  !filesPanelActive && "invisible absolute inset-0",
                )}
              >
                <RenderErrorBoundary
                  name="this workspace pane"
                  resetKey={JSON.stringify([conversationId, activeView.flat])}
                >
                  <WorkspacePanelHeaderContext.Provider
                    value={filesPanelActive ? panelHeader : null}
                  >
                    <FilesPanel
                      conversationId={contained ? conversationId : undefined}
                      frameless
                      onFileSelect={openFileViewer}
                      flatView={activeView.flat}
                      showHidden={filesPanelShowHidden}
                      onShowHiddenChange={onShowHiddenChange}
                      sort={filesPanelSort}
                      onSortChange={onSortChange}
                    />
                  </WorkspacePanelHeaderContext.Provider>
                </RenderErrorBoundary>
              </div>
            )}
            {pending ? (
              <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2 text-muted-foreground">
                <Spinner />
                <span className="text-ui">Starting workspace…</span>
              </div>
            ) : frontTerminalKey !== null ? (
              // Show the selected shell's xterm only while its terminal is actually
              // present. The selection is sticky (AppShell never prunes it off the
              // list), so during a transient terminals-list churn this falls back to
              // the default view and the xterm reappears when the terminal returns.
              <RailTerminalView
                conversationId={conversationId}
                terminalKey={frontTerminalKey}
                readOnly={!isOwnerLevel(permissionLevel)}
                autoFocus={autoFocusSelectedTerminal}
              />
            ) : frontFilePath !== null ? (
              <ResponsiveViewerSlot mobile={isMobile} mobileTarget={mobileFileTarget}>
                <FileViewer
                  syncUrl={!contained}
                  agentId={agentId}
                  mobileOverlay={isMobile}
                  frameless
                  open
                  mediaActive={isMobile ? mobileFileTarget != null : open}
                  conversationId={conversationId}
                  path={frontFilePath}
                  position={filePosition}
                  onClose={isMobile && onMobileFileClose ? onMobileFileClose : onShowScopeView}
                  onCloseTab={isMobile && onMobileFileClose ? onMobileFileClose : handleCloseTab}
                  onExitFullScreen={maximized && !isMobile ? onToggleMaximized : undefined}
                  onNavigateTo={openFileViewer}
                  permissionLevel={permissionLevel}
                  onCommentsOpenChange={onCommentsOpenChange}
                  onShare={onShareFile}
                  shareDisabledReason={shareDisabledReason}
                  sort={filesPanelSort}
                />
              </ResponsiveViewerSlot>
            ) : scopeView === "space" && spaceRail.selected !== null ? (
              // Phones show the space in its drawer; the hidden rail keeps only the
              // selection for a return to desktop, so the space never runs twice.
              isMobile ? null : (
                spaceRail.render(spaceRail.selected, {
                  shown: open && !inert,
                  fullScreen: spaceFullScreen,
                  toolbar: spaceFullScreen ? spaceToolbar : null,
                })
              )
            ) : scopeView === "sidechat" ? (
              // A side chat: a forked child conversation streamed here in its own
              // scoped surface, beside the still-active main chat. Phones show it
              // in the side-chats drawer instead, so it never mounts twice.
              selectedSideChatPane
            ) : scopeView === "browser" ? (
              // Browser soft tab — BrowserPane self-gates and measures this rail
              // slot to position the native view over it.
              <BrowserPane
                key={browsers.viewId}
                conversationId={browsers.viewId!}
                agentBrowser={browsers.agentBrowser}
                active={open && browserActive}
                focus={browserFocus?.viewId === browsers.viewId ? browserFocus.target : null}
                onFocused={clearBrowserFocus}
                className="min-h-0 flex-1"
              />
            ) : scopeView === "chrome-browser" ? (
              <RenderErrorBoundary name="Chrome browser" resetKey={conversationId}>
                <ChromeBrowserPane
                  key={conversationId}
                  conversationId={conversationId}
                  readOnly={!isOwnerLevel(permissionLevel)}
                  active={open && !inert}
                  className="min-h-0 flex-1"
                  pickedTabId={chromeBrowser.pickedTabId}
                  onTabsChange={chromeBrowser.applyReport}
                  onNewTabsDropped={chromeBrowser.dropOpening}
                  onNewTabSent={chromeBrowser.markNewTabSent}
                  focusAddress={chromeAddressFocus === conversationId}
                  onFocused={clearChromeAddressFocus}
                />
              </RenderErrorBoundary>
            ) : scopeView === "github" ? (
              <RenderErrorBoundary name="pull requests" resetKey={conversationId}>
                <PullRequestPanel conversationId={conversationId} active={open && !inert} />
              </RenderErrorBoundary>
            ) : scopeView === "tasks" && conversationId ? (
              <RenderErrorBoundary name="tasks" resetKey={conversationId}>
                <TasksPanel
                  conversationId={conversationId}
                  active={open && !inert}
                  renderWorkflowRuns={(workflowId) => (
                    <SessionDescendantRuns sessionId={conversationId} workflowId={workflowId} />
                  )}
                />
              </RenderErrorBoundary>
            ) : scopeView === "subagents" && rootSessionId ? (
              <SubagentPanelOpenerContext.Provider value={subagentPanelOpener ?? null}>
                <SubagentsPanel conversationId={conversationId} rootSessionId={rootSessionId} />
              </SubagentPanelOpenerContext.Provider>
            ) : scopeView === "empty" ? (
              <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center text-muted-foreground">
                {!toolStripRendered && <PlusIcon className="size-6" />}
                <p className="text-sm">
                  {toolStripRendered
                    ? "Choose a tool from the right sidebar."
                    : "Open a Workspace tab from the + menu."}
                </p>
              </div>
            ) : null}
          </RenderErrorBoundary>
        </div>
      </div>
      {masked && <WorkspaceMaskPlaceholder ref={maskPlaceholderRef} />}
    </aside>
  );
  return (
    <>
      {toolStripRendered &&
        createPortal(
          <SessionToolStrip
            tools={sessionTools}
            activeId={activeSessionToolId}
            onSelect={selectSessionTool}
            onCollapse={() => onHide?.()}
          />,
          toolStripHost,
        )}
      <WorkspacePanelHeaderContext.Provider value={panelHeader}>
        {rail}
      </WorkspacePanelHeaderContext.Provider>
      {isMobile && <SpaceMobileDrawer state={spaceRail} />}
      {/* The rail is `hidden` on phones, so the drawer renders beside it. A
        portal to the body would escape the embed's scoped styles. */}
      {isMobile && (
        <MobilePanelDrawer
          open={mobileSideChatsOpen}
          title="Side chats"
          onClose={() => onMobileSideChatsOpenChange?.(false)}
          testId="side-chats-panel-drawer"
          // Keep live side-chat work mounted while the drawer is closed.
          keepMounted
        >
          <div
            role="tablist"
            aria-label="Side chats"
            className="flex shrink-0 items-center gap-1 overflow-x-auto border-border border-b px-2 py-1.5"
          >
            {sideChats.tabs.map((childId) => (
              <SideChatDrawerTab
                key={sideChats.tabKey(childId)}
                label={chatTabLabels[childId] ?? childId}
                active={sideChats.selected === childId}
                subagent={subagentSessionIdFromTab(childId) !== null}
                onSelect={() => sideChats.select(childId)}
                onClose={() => void closeSideChat(childId)}
                onRename={renameSideChatFor(childId)}
                onRenamingChange={(renaming) => sideChats.setRenaming(childId, renaming)}
              />
            ))}
            {onNewSideChat && (
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label="New side chat"
                onClick={() => onNewSideChat()}
              >
                <PlusIcon className="size-4" />
              </Button>
            )}
          </div>
          {selectedSideChatPane ?? (
            <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center">
              <MessagesSquareIcon className="size-6 text-muted-foreground" />
              <p className="max-w-[36ch] text-sm text-muted-foreground">
                Tap + to ask a question without affecting the main conversation.
              </p>
            </div>
          )}
        </MobilePanelDrawer>
      )}
    </>
  );
}

export const WorkspacePanel = memo(WorkspacePanelImpl);
