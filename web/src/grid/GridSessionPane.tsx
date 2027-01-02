import { DEFAULT_FILES_PANEL_PREFERENCES } from "@/lib/filesPanelPreferences";
import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ComponentProps,
  Suspense,
} from "react";
import { createPortal } from "react-dom";
import { useQueryClient } from "@tanstack/react-query";
import { useDraggable, useDroppable } from "@dnd-kit/core";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { cn } from "@/lib/utils";
import { Maximize2Icon, XIcon } from "lucide-react";
import { SideChatPane } from "@/components/chat/SideChatPane";
import { SessionHarnessPicker } from "@/components/composer/SessionHarnessPicker";
import { useSessionPickerInputs } from "@/components/composer/sessionPickerInputs";
import { useSessionHarnessPickerProps } from "@/components/composer/useSessionHarnessPickerProps";
import { ComposerPermissionPicker } from "@/components/composer/ComposerControls";
import { HostBadge } from "@/components/HostBadge";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import { Button } from "@/components/ui/button";
import { useBrowserAgentRelay } from "@/hooks/useBrowserAgentRelay";
import { useInertRef } from "@/hooks/useInertRef";
import { useUiOpenFile } from "@/hooks/useUiOpenFile";
import { useChildSessions } from "@/hooks/useChildSessions";
import { useConversationEntryState } from "@/hooks/useConversationEntryState";
import { useCanEdit } from "@/hooks/usePermissions";
import { useRunnerHealthRegistration, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useSession, useRootSessionId } from "@/hooks/useSession";
import {
  livenessRowFromSession,
  STARTING_GRACE_S,
  useSessionLiveness,
} from "@/hooks/useSessionLiveness";
import { terminalTabKey, useDeleteTerminal } from "@/hooks/useTerminals";
import { useWorkspaceResources } from "@/shell/useWorkspaceResources";
import { supportsBrowser } from "@/lib/nativeBridge";
import { isNativeWrapper, nativeCodingAgentForSubagentWrapper } from "@/lib/nativeCodingAgents";
import { handOffClaudeDraft } from "@/lib/claudeTerminalDraft";
import { isEditorLevel, isOwnerLevel } from "@/lib/permissionsApi";
import { isSandboxResumeActive } from "@/lib/sandboxResume";
import { isSandboxLaunchStopped } from "@/lib/sandboxStatus";
import { canAutoWakeSandbox, useSandboxAutoWake } from "@/hooks/useSandboxAutoWake";
import {
  resumeSandbox,
  resumeSandboxOrThrow,
  useSandboxResumeObserver,
  useSandboxResumeState,
} from "@/store/sandboxResume";
import { subAgentComposerLabel } from "@/shell/subagentLabel";
import type { Session } from "@/lib/types";
import { retrySession } from "@/lib/sessionsApi";
import { readOnlyReasonForSessionLabels } from "@/lib/sessionCapabilities";
import { readTranscriptViewDefault } from "@/lib/transcriptViewPreferences";
import { MainTerminalView } from "@/shell/MainTerminalView";
import { TerminalFirstContextProvider, type TerminalFirstView } from "@/shell/TerminalFirstContext";
import { ViewModeToggle } from "@/shell/ViewModeToggle";
import { Link } from "@/lib/routing";
import {
  readSessionWorkspaceState,
  writeSessionWorkspaceState,
  type SessionWorkspaceState,
} from "@/lib/sessionWorkspaceState";
import {
  readInitialWorkspaceTab,
  readPinnedWorkspaceTabs,
  isDefaultWorkspaceTab,
} from "@/lib/workspaceTabPreferences";
import { CloseShellDialog } from "@/shell/CloseShellDialog";
import {
  joinShellTabsCloses,
  type ShellTabsClose,
  useShellCloseRequest,
} from "@/shell/shellCloseCheck";
import {
  LazyWorkspaceTabsHost,
  routeToWorkspaceTabs,
  useTabsSidebar,
} from "@/shell/workspaceTabsRouting";
import {
  FileViewerContext,
  type FileNavigationGuard,
  type FilePosition,
  type OpenFileOptions,
} from "@/shell/FileViewerContext";
import type { RightRailTab } from "@/shell/railTabs";
import type { ChangedSort } from "@/shell/FlatFileList";
import { type ShellCloseCallbacks, WorkspacePanel } from "@/shell/WorkspacePanel";
import { revealFolderInFilesPanel } from "@/shell/FilesPanel";
import { selectPullRequestInPanel } from "@/shell/selectPullRequestInPanel";
import { citedFilePosition } from "@/shell/filePositionState";
import { useGridSessions } from "./GridSessionsContext";
import { ENABLED_COMPOSER_INPUT_SELECTOR } from "@/components/composer/engine/composerInput";
import { useGridPermissionControl, type GridPermissionControl } from "./useGridPermissionControl";
import { useSharedSessionDraft } from "./sharedSessionDraft";

export type GridWorkspacePanelProps = Pick<
  ComponentProps<typeof WorkspacePanel>,
  "open" | "width" | "handleProps" | "maximized" | "onToggleMaximized"
>;

export function GridSessionPane({
  sessionId,
  area,
  selected,
  focusRequest = null,
  onActivate,
  workspaceTarget,
  workspacePanel,
  onOpenWorkspace,
}: {
  sessionId: string;
  area?: string;
  selected: boolean;
  /** A new object asks this cell to take keyboard focus. */
  focusRequest?: object | null;
  onActivate: () => void;
  workspaceTarget: HTMLDivElement | null;
  workspacePanel: GridWorkspacePanelProps;
  onOpenWorkspace: () => void;
}) {
  const queryClient = useQueryClient();
  const { session, isLoading: sessionLoading } = useSession(sessionId);
  const state = useConversationEntryState(sessionId);
  const canEdit = useCanEdit(sessionId);
  const serverInfo = useServerInfo();
  const permissionLevel = session?.permissionLevel ?? (canEdit ? null : 1);
  const grids = useGridSessions()!;
  useSharedSessionDraft(sessionId);
  const title = session?.title || "Session";
  const {
    attributes,
    listeners,
    setNodeRef: setDragNodeRef,
    setActivatorNodeRef,
    isDragging,
  } = useDraggable({ id: sessionId, data: { title } });
  const {
    setNodeRef: setDropNodeRef,
    active,
    isOver,
  } = useDroppable({ id: sessionId, data: { title } });
  const paneRef = useRef<HTMLElement | null>(null);
  const chatRef = useRef<HTMLDivElement>(null);
  const setPaneRef = useCallback(
    (node: HTMLElement | null) => {
      paneRef.current = node;
      setDragNodeRef(node);
      setDropNodeRef(node);
    },
    [setDragNodeRef, setDropNodeRef],
  );
  const healthSessions = useMemo(() => [{ id: sessionId }], [sessionId]);
  useRunnerHealthRegistration(healthSessions);
  useBrowserAgentRelay(sessionId);
  const runnerOnline = useSessionRunnerOnline(sessionId);
  const liveness = useSessionLiveness(sessionId, livenessRowFromSession(session), {
    turnActive: state.status === "streaming",
    launchedAt: state.runnerLaunchedAt,
  });
  const unreachable = liveness.kind === "host_offline" || liveness.kind === "local_stranded";
  // A cell's file links and view actions wake its asleep sandbox with the full-screen view's gates.
  const wakeLaunch = state.sandboxStatus ?? session?.sandboxStatus ?? null;
  useSandboxAutoWake(
    sessionId,
    !session || liveness.kind === "unknown"
      ? null
      : canAutoWakeSandbox({
          asleep: liveness.kind === "host_asleep",
          launching: wakeLaunch !== null && !isSandboxLaunchStopped(wakeLaunch),
          canEdit:
            isEditorLevel(permissionLevel) &&
            readOnlyReasonForSessionLabels(session, null) === null &&
            !subAgentComposerLabel(session),
          status: session.status,
        }),
    () => void resumeSandbox(sessionId),
  );
  useSandboxResumeObserver(sessionId);
  const sandboxResuming = isSandboxResumeActive(useSandboxResumeState(sessionId));
  const permission = useGridPermissionControl(session, permissionLevel, unreachable);
  const wrapper = session?.labels?.["omnigent.wrapper"];
  const isClaudeNative = wrapper === "claude-code-native-ui";
  const terminalFirst = session?.labels?.["omnigent.ui"] === "terminal";
  const rootSessionId = useRootSessionId(sessionId, session?.parentSessionId);
  const { children: childSessions } = useChildSessions(rootSessionId);
  const {
    canBrowseWorkspace: canBrowse,
    environmentQuery: environment,
    pendingWorkspaceRoot,
    showFilesPanel: showFiles,
    changedCount,
    changedFiles,
    isChangedPath,
    terminals,
    agentTerminal,
    openTerminals,
  } = useWorkspaceResources({
    sessionId,
    permissionLevel,
    shareWorkspaceFiles: session?.shareWorkspaceFiles,
    workspace: session?.workspace,
    terminalPending: state.terminalPending,
    terminalFirst,
  });
  const [view, setViewState] = useState<TerminalFirstView>(() => {
    try {
      const saved = sessionStorage.getItem(`omnigent.web.panel-key:${sessionId}`);
      if (saved !== null) return saved === "__chat__" ? "chat" : "terminal";
    } catch {
      /* Storage can be unavailable. */
    }
    return readTranscriptViewDefault();
  });
  const setView = useCallback(
    (next: TerminalFirstView) => {
      if (terminalFirst && isClaudeNative && next !== view) {
        handOffClaudeDraft(sessionId, next);
      }
      setViewState(next);
      try {
        sessionStorage.setItem(
          `omnigent.web.panel-key:${sessionId}`,
          next === "chat" ? "__chat__" : "",
        );
      } catch {
        /* The view still works without persistence. */
      }
    },
    [sessionId, terminalFirst, isClaudeNative, view],
  );
  const showTerminal = terminalFirst && view === "terminal";
  const [terminalOpened, setTerminalOpened] = useState(showTerminal);
  useEffect(() => {
    if (showTerminal) setTerminalOpened(true);
  }, [showTerminal]);
  const setChatRef = useInertRef(showTerminal, chatRef);
  const terminalInertRef = useInertRef<HTMLDivElement>(!showTerminal);
  // A connected terminal focuses itself as the cell activates; otherwise focus
  // the chat composer, or the cell itself when there is nothing to type into.
  const handledFocusRequest = useRef<object | null>(null);
  useEffect(() => {
    const pane = paneRef.current;
    if (!focusRequest || focusRequest === handledFocusRequest.current || !pane) return;
    handledFocusRequest.current = focusRequest;
    if (pane.contains(document.activeElement)) return;
    const composer = showTerminal
      ? undefined
      : Array.from(
          chatRef.current?.querySelectorAll<HTMLElement>(ENABLED_COMPOSER_INPUT_SELECTOR) ?? [],
        ).at(-1);
    (composer ?? pane).focus({ preventScroll: true });
  }, [focusRequest, showTerminal]);
  const hadTerminal = useRef(false);
  useEffect(() => {
    if (agentTerminal) hadTerminal.current = true;
  }, [agentTerminal]);
  const launchPending =
    state.runnerLaunchedAt != null && Date.now() - state.runnerLaunchedAt < STARTING_GRACE_S * 1000;
  const terminalStartingUp =
    !agentTerminal &&
    !nativeCodingAgentForSubagentWrapper(wrapper) &&
    (state.sessionStatus !== "failed" || state.status === "streaming" || launchPending) &&
    (sessionLoading ||
      launchPending ||
      (state.sandboxStatus != null && state.sandboxStatus.stage !== "failed") ||
      ((state.terminalPending || session?.terminalPending) &&
        ["online", "starting", "unknown"].includes(liveness.kind)) ||
      (state.status === "streaming" && liveness.kind !== "online") ||
      (!hadTerminal.current &&
        liveness.kind === "online" &&
        !!session?.createdAt &&
        Date.now() / 1000 - session.createdAt < STARTING_GRACE_S));
  const resume = useCallback(async () => {
    // An asleep sandbox joins its shared resume, so Resume never races another wake.
    if (liveness.kind === "host_asleep") return resumeSandboxOrThrow(sessionId);
    const result = await retrySession(sessionId);
    if (!result.recovered)
      throw new Error("The session is already connected; no recovery was performed");
  }, [sessionId, liveness.kind]);
  const deleteTerminal = useDeleteTerminal(sessionId);
  // Shells whose kill is in flight; a bulk close kills several at once, and the
  // mutation's ``variables`` holds only the last.
  const [killingTerminalIds, setKillingTerminalIds] = useState<readonly string[]>([]);
  const deletingTerminalId = deleteTerminal.isPending ? deleteTerminal.variables : undefined;
  const closingTerminalKeys = useMemo(
    () =>
      terminals
        .filter(
          (terminal) =>
            killingTerminalIds.includes(terminal.id) || terminal.id === deletingTerminalId,
        )
        .map(terminalTabKey),
    [terminals, killingTerminalIds, deletingTerminalId],
  );
  const [workspace, setWorkspace] = useState<SessionWorkspaceState>(() => {
    const saved = readSessionWorkspaceState(sessionId);
    return {
      rightRailTab: saved.rightRailTab ?? readInitialWorkspaceTab(),
      openPanels: saved.openPanels ?? [],
      openFiles: saved.openFiles ?? [],
      selectedFilePath: saved.selectedFilePath ?? null,
      selectedTerminalKey: saved.selectedTerminalKey ?? null,
    };
  });
  useEffect(() => writeSessionWorkspaceState(sessionId, workspace), [sessionId, workspace]);
  const updateWorkspace = useCallback((patch: SessionWorkspaceState) => {
    setWorkspace((previous) => ({ ...previous, ...patch }));
  }, []);
  const closeShell = useShellCloseRequest<ShellTabsClose>(sessionId, "grid_close", (closes) => {
    const { keys, callbacks } = joinShellTabsCloses(closes);
    callbacks.onConfirmed?.();
    for (const terminal of terminals.filter((each) => keys.includes(terminalTabKey(each)))) {
      const key = terminalTabKey(terminal);
      setKillingTerminalIds((ids) => [...ids, terminal.id]);
      // mutateAsync settles per call; mutate's own callbacks fire only for the last one.
      deleteTerminal
        .mutateAsync(terminal.id)
        .then(
          // Read the selection when the delete lands, so a shell selected meanwhile stays selected.
          () =>
            setWorkspace((previous) =>
              previous.selectedTerminalKey === key
                ? { ...previous, selectedTerminalKey: null }
                : previous,
            ),
          () => callbacks.onFailed?.(key),
        )
        .finally(() => setKillingTerminalIds((ids) => ids.filter((id) => id !== terminal.id)));
    }
  });
  const pendingClose = closeShell.pending ? joinShellTabsCloses(closeShell.pending.items) : null;
  const terminalsToClose = terminals.filter((terminal) =>
    pendingClose?.keys.includes(terminalTabKey(terminal)),
  );
  // Closes idle shells at once and asks about the rest; a bulk close asks once for all of them.
  // An older server can't tell, so there every close asks.
  const requestCloseTerminals = (keys: string[], callbacks?: ShellCloseCallbacks) => {
    if (keys.length === 0) return;
    const ids = terminals
      .filter((terminal) => keys.includes(terminalTabKey(terminal)))
      .map((terminal) => terminal.id);
    closeShell.request({ keys, callbacks }, ids.length === keys.length ? ids : null);
  };
  const [sort, setSort] = useState<ChangedSort>(DEFAULT_FILES_PANEL_PREFERENCES.sort);
  const [showHidden, setShowHidden] = useState(false);
  const [position, setPosition] = useState<FilePosition>();
  const navigationGuard = useRef<FileNavigationGuard | null>(null);
  const registerNavigationGuard = useCallback((guard: FileNavigationGuard) => {
    navigationGuard.current = guard;
    return () => {
      if (navigationGuard.current === guard) navigationGuard.current = null;
    };
  }, []);
  // With the workspace_sidebar_v2 flag, the cell's sidebar shows as tabs, where its files,
  // pages and shells open.
  const tabsSidebar = useTabsSidebar();
  const navigateWorkspace = useCallback(
    (path: string | null, options: OpenFileOptions | undefined, apply: () => void) => {
      if (navigationGuard.current) navigationGuard.current(path, options, apply);
      else apply();
    },
    [],
  );
  // Leaving the grid (the shell's Close) asks this cell's viewer about unsaved edits too.
  const registerShellNavigationGuard = useContext(FileViewerContext)?.registerNavigationGuard;
  useEffect(
    () =>
      registerShellNavigationGuard?.((path, options, navigate) => {
        if (path === null) navigateWorkspace(null, options, navigate);
        else navigate();
      }),
    [registerShellNavigationGuard, navigateWorkspace],
  );
  const openFile = useCallback(
    (path: string, options?: OpenFileOptions) => {
      if (tabsSidebar) {
        onOpenWorkspace();
        void routeToWorkspaceTabs((tabs) =>
          tabs.openWorkspaceFileLink(sessionId, path, options, "user"),
        );
        return;
      }
      navigateWorkspace(path, options, () => {
        onOpenWorkspace();
        setPosition(citedFilePosition(options));
        setWorkspace((previous) => ({
          ...previous,
          selectedFilePath: path,
          selectedTerminalKey: null,
          openFiles: previous.openFiles?.includes(path)
            ? previous.openFiles
            : [...(previous.openFiles ?? []), path],
        }));
      });
    },
    [tabsSidebar, sessionId, navigateWorkspace, onOpenWorkspace],
  );
  useUiOpenFile(sessionId, selected && canBrowse, openFile);
  const showTab = useCallback(
    (rightRailTab: RightRailTab | null) => {
      if (tabsSidebar) {
        void routeToWorkspaceTabs(async (tabs) =>
          tabs.isWorkspacePage(rightRailTab)
            ? tabs.openWorkspacePage(sessionId, rightRailTab)
            : { ok: true },
        );
        return;
      }
      setWorkspace((previous) => ({
        ...previous,
        rightRailTab,
        selectedFilePath: null,
        selectedTerminalKey: null,
        openPanels:
          isDefaultWorkspaceTab(rightRailTab) && !readPinnedWorkspaceTabs().includes(rightRailTab)
            ? [...new Set([...(previous.openPanels ?? []), rightRailTab])]
            : previous.openPanels,
      }));
    },
    [tabsSidebar, sessionId],
  );
  const selectTab = useCallback(
    (rightRailTab: RightRailTab | null) => {
      navigateWorkspace("", undefined, () => showTab(rightRailTab));
    },
    [navigateWorkspace, showTab],
  );
  // The workspace panel already asks the file on screen about unsaved edits before closing
  // it, and background tabs have no viewer, so closing a tab drops it without asking again.
  const closeFile = useCallback((path: string) => {
    setWorkspace((previous) => ({
      ...previous,
      openFiles: previous.openFiles?.filter((file) => file !== path),
      selectedFilePath: previous.selectedFilePath === path ? null : previous.selectedFilePath,
    }));
  }, []);
  const openTerminal = useCallback(
    (key: string) => {
      if (tabsSidebar) {
        onOpenWorkspace();
        void routeToWorkspaceTabs((tabs) => tabs.openWorkspaceTerminal(sessionId, key));
        return;
      }
      navigateWorkspace("", undefined, () => {
        onOpenWorkspace();
        updateWorkspace({ selectedFilePath: null, selectedTerminalKey: key });
      });
    },
    [tabsSidebar, sessionId, navigateWorkspace, updateWorkspace, onOpenWorkspace],
  );
  const fileContext = useMemo(
    () => ({
      openFile,
      registerNavigationGuard,
      guardFileNavigation: navigateWorkspace,
      openGithubTab: (prUrl?: string) => {
        if (tabsSidebar) {
          onOpenWorkspace();
          void routeToWorkspaceTabs((tabs) =>
            tabs.showWorkspacePullRequests(
              sessionId,
              prUrl ? { kind: "pull", url: prUrl, overview: true } : { kind: "overview" },
            ),
          );
          return;
        }
        navigateWorkspace("", undefined, () => {
          if (prUrl) selectPullRequestInPanel(queryClient, sessionId, prUrl);
          showTab("github");
          onOpenWorkspace();
        });
      },
      openFolder: showFiles
        ? (absolutePath: string) =>
            navigateWorkspace(absolutePath, undefined, () => {
              revealFolderInFilesPanel(sessionId, absolutePath);
              showTab("files");
              onOpenWorkspace();
            })
        : undefined,
      conversationId: sessionId,
      workspaceRoot: environment.data?.root ?? null,
      workspaceHome: environment.data?.home ?? null,
      pendingWorkspaceRoot,
      sandboxResumable: session?.hostResumable ?? false,
      sessionHostId: session?.hostId,
      isChangedPath,
    }),
    [
      tabsSidebar,
      openFile,
      registerNavigationGuard,
      queryClient,
      navigateWorkspace,
      showTab,
      onOpenWorkspace,
      showFiles,
      sessionId,
      environment.data,
      pendingWorkspaceRoot,
      session?.hostResumable,
      session?.hostId,
      isChangedPath,
    ],
  );
  const rightRailTab =
    !showFiles && ["files", "changes", "github"].includes(workspace.rightRailTab ?? "")
      ? "subagents"
      : (workspace.rightRailTab ?? null);
  return (
    <TerminalFirstContextProvider
      value={{
        isClaudeNative,
        isNativeWrapper: isNativeWrapper(wrapper),
        isTerminalFirst: terminalFirst,
        isShellView: false,
        view,
        terminalViewKey: null,
        setView,
        terminalsAvailable: agentTerminal !== null,
        terminalStartingUp,
      }}
    >
      <FileViewerContext.Provider value={fileContext}>
        <section
          ref={setPaneRef}
          style={{ gridArea: area }}
          data-grid-session={sessionId}
          data-active={selected}
          aria-label={`${title}${selected ? " (active)" : ""}`}
          tabIndex={-1}
          onClickCapture={onActivate}
          onFocusCapture={onActivate}
          className={cn(
            "relative flex min-h-0 min-w-0 flex-col overflow-hidden rounded-lg border bg-background outline-none",
            selected && "border-brand-accent/50 shadow-lg",
            isDragging && "opacity-50",
          )}
        >
          <header
            className={cn(
              "flex h-8 shrink-0 items-center border-b px-1",
              selected && "bg-brand-accent/10",
            )}
          >
            <button
              type="button"
              ref={setActivatorNodeRef}
              {...attributes}
              {...listeners}
              aria-label={`Move ${title}`}
              title="Drag to another cell to swap positions"
              className={cn(
                "h-full min-w-0 flex-1 touch-none cursor-grab truncate px-1 text-left text-sm leading-normal font-medium select-none active:cursor-grabbing focus-visible:outline-2 focus-visible:outline-ring",
                !selected && "text-muted-foreground",
              )}
            >
              {title}
            </button>
            <ViewModeToggle hotkeyEnabled={selected && !workspacePanel.maximized} alwaysVisible />
            <Button asChild variant="ghost" size="icon-xs">
              <Link
                draggable={false}
                to={`/c/${sessionId}`}
                aria-label={`Open ${title} full screen`}
              >
                <Maximize2Icon className="size-3.5" />
              </Link>
            </Button>
            <Button
              variant="ghost"
              size="icon-xs"
              aria-label={`Remove ${title} from grid`}
              onClick={() => grids.closePane(sessionId)}
            >
              <XIcon className="size-4" />
            </Button>
          </header>
          <div className="relative min-h-0 min-w-0 flex-1 overflow-hidden">
            <div ref={setChatRef} className={cn("h-full", showTerminal && "hidden")}>
              <RenderErrorBoundary name="chat" resetKey={sessionId}>
                <SideChatPane
                  childId={sessionId}
                  fullSession
                  readOnly={!canEdit}
                  gridComposer={{
                    leading: session && (
                      <>
                        <HostBadge
                          sessionId={sessionId}
                          appearance="composer"
                          readOnly={!canEdit}
                          launch={state.sandboxStatus}
                          starting={sandboxResuming}
                        />
                        <GridPermissionPicker permission={permission} />
                      </>
                    ),
                    trailing: session && (
                      <GridSessionHarnessPicker
                        sessionId={sessionId}
                        session={session}
                        canEdit={canEdit}
                        unreachable={unreachable}
                        runnerOnline={runnerOnline}
                      />
                    ),
                    cyclePermissionMode: permission.cycle,
                  }}
                />
              </RenderErrorBoundary>
            </div>
            {terminalFirst && (agentTerminal !== null || showTerminal || terminalOpened) && (
              <div
                className={cn(
                  "absolute inset-0 flex flex-col",
                  !showTerminal && "invisible opacity-0",
                )}
                ref={terminalInertRef}
                aria-hidden={!showTerminal}
              >
                <RenderErrorBoundary name="terminal" resetKey={sessionId}>
                  <MainTerminalView
                    conversationId={sessionId}
                    visible={showTerminal}
                    active={selected && !workspacePanel.maximized}
                    className="pt-0"
                    readOnly={!session || !isOwnerLevel(permissionLevel)}
                    runnerOnline={runnerOnline}
                    onResume={canEdit ? resume : undefined}
                    sandboxOffline={liveness.kind === "host_asleep"}
                  />
                </RenderErrorBoundary>
              </div>
            )}
          </div>
          {isOver && active?.id !== sessionId && (
            <div
              data-testid="grid-move-ghost"
              className="pointer-events-none absolute inset-0 z-50 flex items-center justify-center rounded-lg border-2 border-dashed border-brand-accent bg-brand-accent/25"
            >
              {/* <span className="rounded-md border bg-background/95 px-3 py-2 text-sm shadow-sm"> */}
              {/* Swap with {title} */}
              {/* </span> */}
            </div>
          )}
          <CloseShellDialog
            open={pendingClose !== null}
            shellCount={pendingClose?.keys.length}
            shellLabel={terminalsToClose.length === 1 ? terminalsToClose[0].name : null}
            busy={closeShell.pending?.busy}
            onCancel={closeShell.cancel}
            onConfirm={closeShell.confirm}
          />
        </section>
        {/* Keep inactive views mounted so switching cells preserves unsaved edits. */}
        {workspaceTarget &&
          createPortal(
            <div className={selected && workspacePanel.open ? "contents" : "hidden"}>
              {tabsSidebar ? (
                <Suspense fallback={null}>
                  <LazyWorkspaceTabsHost
                    contained
                    keyboardTarget={selected}
                    bindsHistory={selected}
                    conversationId={sessionId}
                    sessionHarness={state.sessionHarness}
                    agentId={state.boundAgentId ?? session?.agentId ?? null}
                    {...workspacePanel}
                    open={selected && workspacePanel.open}
                    inert={!selected || !workspacePanel.open}
                    showFilesPanel={showFiles}
                    showGithubTab={showFiles}
                    showTasksTab={
                      (isFeatureEnabled(serverInfo, "workflows") &&
                        serverInfo !== "loading" &&
                        serverInfo.session_journal === true) ||
                      (state.todos?.length ?? 0) > 0
                    }
                    showBrowserTab={supportsBrowser()}
                    showChromeBrowser={isFeatureEnabled(serverInfo, "chrome_browser")}
                    chromeBrowserPending={serverInfo === "loading"}
                    onReveal={onOpenWorkspace}
                    changedCount={changedCount}
                    changedFiles={changedFiles}
                    subagentsWorking={childSessions.filter((child) => child.busy).length}
                    agentCount={childSessions.length + 1}
                    rootSessionId={rootSessionId}
                    terminals={terminals}
                    terminalKeys={session ? openTerminals : null}
                    openTerminalTab={openTerminal}
                    permissionLevel={permissionLevel}
                    filesPanelSort={sort}
                    onSortChange={setSort}
                    filesPanelShowHidden={showHidden}
                    onShowHiddenChange={setShowHidden}
                    liveness={liveness}
                  />
                </Suspense>
              ) : (
                <WorkspacePanel
                  contained
                  keyboardTarget={selected}
                  conversationId={sessionId}
                  sessionHarness={state.sessionHarness}
                  agentId={state.boundAgentId ?? session?.agentId ?? null}
                  {...workspacePanel}
                  open={selected && workspacePanel.open}
                  inert={!selected || !workspacePanel.open}
                  rightRailTab={rightRailTab}
                  onRightRailTabChange={selectTab}
                  openPanels={workspace.openPanels ?? []}
                  onClosePanel={(tab) => {
                    setWorkspace((previous) => {
                      const remaining = previous.openPanels?.filter((panel) => panel !== tab) ?? [];
                      return {
                        ...previous,
                        openPanels: remaining,
                        rightRailTab:
                          previous.rightRailTab === tab
                            ? (remaining.at(-1) ?? readInitialWorkspaceTab())
                            : previous.rightRailTab,
                      };
                    });
                  }}
                  showFilesPanel={showFiles}
                  showGithubTab={showFiles}
                  showTasksTab={
                    (isFeatureEnabled(serverInfo, "workflows") &&
                      serverInfo !== "loading" &&
                      serverInfo.session_journal === true) ||
                    (state.todos?.length ?? 0) > 0
                  }
                  showBrowserTab={supportsBrowser()}
                  showChromeBrowser={isFeatureEnabled(serverInfo, "chrome_browser")}
                  chromeBrowserPending={serverInfo === "loading"}
                  onReveal={onOpenWorkspace}
                  changedCount={changedCount}
                  subagentsWorking={childSessions.filter((child) => child.busy).length}
                  agentCount={childSessions.length + 1}
                  rootSessionId={rootSessionId}
                  selectedFilePath={canBrowse ? (workspace.selectedFilePath ?? null) : null}
                  filePosition={position}
                  openFiles={canBrowse ? (workspace.openFiles ?? []) : []}
                  openFileViewer={openFile}
                  onCloseFile={closeFile}
                  onShowScopeView={() => selectTab(rightRailTab)}
                  onCommentsOpenChange={() => {}}
                  openTerminalTab={openTerminal}
                  openTerminals={openTerminals}
                  selectedTerminalKey={
                    openTerminals.includes(workspace.selectedTerminalKey ?? "")
                      ? (workspace.selectedTerminalKey ?? null)
                      : null
                  }
                  closingTerminalKeys={closingTerminalKeys}
                  onCloseTerminal={(key, callbacks) => requestCloseTerminals([key], callbacks)}
                  onCloseTerminals={requestCloseTerminals}
                  maximized={selected && workspacePanel.maximized}
                  permissionLevel={permissionLevel}
                  filesPanelSort={sort}
                  onSortChange={setSort}
                  filesPanelShowHidden={showHidden}
                  onShowHiddenChange={setShowHidden}
                  liveness={liveness}
                />
              )}
            </div>,
            workspaceTarget,
          )}
      </FileViewerContext.Provider>
    </TerminalFirstContextProvider>
  );
}

/** The cell session's permission mode; its owner can switch it as in the main composer. */
function GridPermissionPicker({ permission }: { permission: GridPermissionControl }) {
  const { chip } = permission;
  if (chip === null) return null;
  return (
    <ComposerPermissionPicker
      label="Permission mode"
      value={chip.label || "Permission mode"}
      harness={permission.harness}
      selectedValue={chip.value}
      options={chip.options}
      disabled={!permission.owner || permission.unreachable || permission.busy}
      disabledReason={
        permission.owner ? undefined : "Only the session owner can change the permission mode"
      }
      onSelect={permission.select}
    />
  );
}

/**
 * The cell session's model, effort and Smart Routing picker, from the same props
 * hook as the full-screen composer. It reads and writes this session only; the
 * busy state is this cell's.
 */
function GridSessionHarnessPicker({
  sessionId,
  session,
  canEdit,
  unreachable,
  runnerOnline,
}: {
  sessionId: string;
  session: Session;
  canEdit: boolean;
  unreachable: boolean;
  runnerOnline: boolean | undefined;
}) {
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  // A launching sandbox lists no models until its host is bound; ChatPage previews them.
  const inputs = useSessionPickerInputs(sessionId, session);
  const wrapper = session.labels?.["omnigent.wrapper"] ?? null;
  const picker = useSessionHarnessPickerProps({
    sessionId,
    hostId: session.hostId,
    inputs,
    agentName: session.agentName,
    wrapperLabel: wrapper,
    isNativeWrapper: isNativeWrapper(wrapper),
    runnerOnline,
    gates: {
      // A cell the viewer can't edit is read-only, as the full-screen composer treats it.
      permissionLevel: canEdit ? (session.permissionLevel ?? null) : 1,
      readOnlyReason: readOnlyReasonForSessionLabels(session, null),
      sendDisabledReason: null,
      unreachable,
    },
  });
  return (
    <SessionHarnessPicker
      appearance="composer"
      busy={busy}
      busyRef={busyRef}
      setBusy={setBusy}
      {...picker}
    />
  );
}
