import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import {
  Profiler,
  type ProfilerOnRenderCallback,
  type ReactNode,
  type RefObject,
  useEffect,
} from "react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import * as sessionsApi from "@/lib/sessionsApi";
import * as identity from "@/lib/identity";
import { useChatStore } from "@/store/chatStore";
import { workspaceTabAriaShortcut, workspaceTabShortcutKeys } from "@/components/KeyboardShortcut";
import { isMacPlatform } from "@/lib/hotkeys";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useSessionAgent } from "@/hooks/useAgents";
import type { SessionLiveness } from "@/hooks/useSessionLiveness";
import type * as UsePermissionsModule from "@/hooks/usePermissions";
import type * as UseTerminalsModule from "@/hooks/useTerminals";
import type * as GadgetRailTabsModule from "@/gadgets/ui/GadgetRailTabs";
import type * as UseIsMobileViewportModule from "@/hooks/useIsMobileViewport";
import type * as FileViewerModule from "./FileViewer";
import { useCreateTerminal, useTerminals } from "@/hooks/useTerminals";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { AGENT_BROWSER_TAB_ID, browserViewId } from "@/lib/browserTabs";
import { emitBrowserActionRequest } from "@/lib/browserActionBus";
import { subagentTabId } from "@/lib/subagentTabs";
import type { Session } from "@/lib/types";
import { type FileNavigationGuard, FileViewerContext } from "./FileViewerContext";
import type { ShellCloseCallbacks } from "./WorkspacePanel";
import type { ChangedSort } from "./FlatFileList";
import type { RightRailTab } from "./railTabs";
import {
  type DefaultWorkspaceTab,
  writeDefaultWorkspaceTab,
  writePinnedWorkspaceTabs,
} from "@/lib/workspaceTabPreferences";
import { resetDesktopCommandsForTests, useDesktopCommand } from "@/lib/desktopCommands";
import { WorkspacePanel } from "./WorkspacePanel";
import { CommentsPanel } from "./CommentsPanel";

// The rail's content children are exercised by their own suites; stub them so
// these tests focus on WorkspacePanel's own logic (the open-file/shell tab
// strips and the content branch that swaps FileViewer ↔ FilesPanel ↔ shell).
// Each stub renders a testid (plus, for FileViewer, the path it was asked to
// show) so we can prove which child mounted without dragging in Monaco / hook
// stacks / xterm.
const paneRenders = vi.hoisted(() => vi.fn());
const useRealFileViewer = vi.hoisted(() => ({ current: false }));
vi.mock("./FileViewer", async (importOriginal) => {
  const { FileViewer: RealFileViewer } = await importOriginal<typeof FileViewerModule>();
  function StubFileViewer({
    path,
    conversationId,
    open,
    mediaActive,
    onExitFullScreen,
  }: {
    path: string;
    conversationId: string;
    open: boolean;
    mediaActive?: boolean;
    onExitFullScreen?: () => void;
  }) {
    paneRenders("file", conversationId);
    return (
      <div
        data-testid="file-viewer-stub"
        data-session={conversationId}
        data-open={open}
        data-media-active={mediaActive}
      >
        {path}
        {onExitFullScreen && (
          <button type="button" onClick={onExitFullScreen}>
            Viewer Escape
          </button>
        )}
      </div>
    );
  }
  return {
    FileViewer: (props: React.ComponentProps<typeof RealFileViewer>) =>
      useRealFileViewer.current ? <RealFileViewer {...props} /> : <StubFileViewer {...props} />,
  };
});
vi.mock("./CodeViewer", () => ({
  CodeViewer: ({
    onDirtyChange,
    onSetActiveSelection,
  }: {
    onDirtyChange?: (dirty: boolean) => void;
    onSetActiveSelection: (selection: {
      start_index: number;
      end_index: number;
      anchor_content: string;
    }) => void;
  }) => (
    <>
      <textarea aria-label="File draft" onChange={() => onDirtyChange?.(true)} />
      <button
        type="button"
        onClick={() =>
          onSetActiveSelection({ start_index: 0, end_index: 5, anchor_content: "alpha" })
        }
      >
        Select text
      </button>
    </>
  ),
}));
vi.mock("./MonacoDiffViewer", () => ({
  prepareDiffEditor: vi.fn(),
  MonacoDiffViewer: () => <div data-testid="diff-viewer" />,
}));
vi.mock("./FilesPanel", () => ({
  // Echo the fixed scope so tests can prove the Files tab renders the tree
  // (flatView=false) and the Changes tab the changed-only list (flatView=true).
  FilesPanel: ({ flatView, conversationId }: { flatView: boolean; conversationId: string }) => {
    paneRenders("files");
    return (
      <div
        data-testid="files-panel-stub"
        data-session={conversationId}
        data-flat-view={String(flatView)}
      />
    );
  },
}));
vi.mock("./SubagentsPanel", () => ({
  SubagentsPanel: () => <div data-testid="subagents-stub" />,
}));
vi.mock("./ContentSearchPanel", () => ({
  ContentSearchPanel: ({ inputRef }: { inputRef: RefObject<HTMLInputElement | null> }) => {
    paneRenders("search");
    return <input data-testid="content-search-stub" ref={inputRef} />;
  },
}));
vi.mock("@/components/BrowserPane/BrowserPane", () => ({
  BrowserPane: ({
    conversationId,
    active,
    focus,
  }: {
    conversationId: string;
    active?: boolean;
    focus?: string | null;
  }) => (
    <div data-testid="browser-pane-stub" data-active={String(active)} data-focus={focus ?? ""}>
      {conversationId}
    </div>
  ),
}));
// The rail terminal view mounts a real xterm/WebSocket; stub it to a marker
// echoing the terminal id it was asked to attach so we can prove the right
// shell tab surfaced.
vi.mock("@/components/blocks/TerminalView", () => ({
  TerminalView: ({ terminalId }: { terminalId: string }) => (
    <div data-testid="terminal-view-stub">{terminalId}</div>
  ),
}));
vi.mock("@/hooks/useTerminals", async (importOriginal) => ({
  ...(await importOriginal<typeof UseTerminalsModule>()),
  useTerminals: vi.fn(() => ({ terminals: [], isLoading: false, error: null })),
  useCreateTerminal: vi.fn(() => ({
    mutate: vi.fn(),
    launch: vi.fn(),
    isPending: false,
    isError: false,
  })),
}));
// The "+" menu reads the agent's declared terminals to gate the Shell entry.
const requestSandboxWakeMock = vi.fn();
vi.mock("@/hooks/useSandboxAutoWake", () => ({
  requestSandboxWake: (id: string) => requestSandboxWakeMock(id),
}));
vi.mock("@/hooks/useAgents", () => ({
  useSessionAgent: vi.fn(() => ({ data: undefined })),
}));
vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));
// Tabs the gadget rail reports, for the cases that keep a gadget open; null uses the real hook.
const gadgetRailTabs = vi.hoisted(() => ({
  value: null as { key: string; label: string }[] | null,
  // More of the rail's state, for cases that pick which gadget is selected and shown.
  state: null as Partial<GadgetRailTabsModule.GadgetRailTabState> | null,
}));
vi.mock("@/gadgets/ui/GadgetRailTabs", async (importOriginal) => {
  const actual = await importOriginal<typeof GadgetRailTabsModule>();
  return {
    ...actual,
    useGadgetRailTabState: (...args: Parameters<typeof actual.useGadgetRailTabState>) => {
      const state = actual.useGadgetRailTabState(...args);
      const tabs = gadgetRailTabs.value === null ? state.tabs : gadgetRailTabs.value;
      return { ...state, tabs, ...gadgetRailTabs.state };
    },
  };
});
// A side chat's pane is covered by its own suite; the stub just names its child.
vi.mock("@/components/chat/SideChatPane", () => ({
  SideChatPane: ({
    childId,
    readOnly,
    fullSession,
    onStart,
  }: {
    childId: string;
    readOnly?: boolean;
    fullSession?: boolean;
    onStart?: (text: string) => Promise<void>;
  }) => (
    <div
      data-testid="side-chat-pane-stub"
      data-read-only={readOnly === undefined ? undefined : String(readOnly)}
      data-full-session={String(fullSession ?? false)}
    >
      {childId}
      {childId.startsWith("pending:") && onStart && (
        <button type="button" onClick={() => void onStart("question")}>
          Start side chat
        </button>
      )}
    </div>
  ),
}));
const canEditMock = vi.hoisted(() => vi.fn(() => true));
vi.mock("@/hooks/usePermissions", async (importOriginal) => ({
  ...(await importOriginal<typeof UsePermissionsModule>()),
  useCanEdit: () => canEditMock(),
}));
const isMobileMock = vi.hoisted(() => vi.fn(() => false));
vi.mock("@/hooks/useIsMobileViewport", async (importOriginal) => ({
  ...(await importOriginal<typeof UseIsMobileViewportModule>()),
  useIsMobileViewport: () => isMobileMock(),
}));
const floatingPanesMock = vi.hoisted(() => vi.fn(() => false));
vi.mock("./useFloatingPanes", () => ({
  useFloatingPanes: () => floatingPanesMock(),
  useFloatingPanesShown: () => floatingPanesMock(),
}));

const useTerminalsMock = vi.mocked(useTerminals);
const useCreateTerminalMock = vi.mocked(useCreateTerminal);
const useSessionAgentMock = vi.mocked(useSessionAgent);

beforeEach(() => {
  vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.clearAllMocks();
  vi.restoreAllMocks();
  isMobileMock.mockReturnValue(false);
  floatingPanesMock.mockReturnValue(false);
  canEditMock.mockReturnValue(true);
  useRealFileViewer.current = false;
  Reflect.deleteProperty(window, "omnigentDesktop");
  useTerminalsMock.mockReturnValue({ terminals: [], isLoading: false, error: null });
  useCreateTerminalMock.mockReturnValue({
    mutate: vi.fn(),
    launch: vi.fn(),
    isPending: false,
    isError: false,
  } as unknown as ReturnType<typeof useCreateTerminal>);
  useSessionAgentMock.mockReturnValue({ data: undefined } as unknown as ReturnType<
    typeof useSessionAgent
  >);
});

/** Presses the chord that picks the Nth fixed workspace tab; returns whether nothing claimed it. */
function pressTabNumber(digit: number): boolean {
  return fireEvent.keyDown(document.body, {
    key: String(digit),
    code: `Digit${digit}`,
    ...(isMacPlatform() ? { ctrlKey: true } : { altKey: true }),
  });
}

/** File-viewer context whose guard stands in for the mounted viewer's unsaved-edits check. */
function fileViewerContextWithGuard(
  guardFileNavigation: FileNavigationGuard,
  registerNavigationGuard?: (guard: FileNavigationGuard) => () => void,
) {
  return {
    openFile: vi.fn(),
    guardFileNavigation,
    registerNavigationGuard,
    openGithubTab: vi.fn(),
    isChangedPath: () => false,
    conversationId: "conv_ws",
    workspaceRoot: null,
    workspaceHome: null,
  };
}

/**
 * Render WorkspacePanel with a complete prop set, overridable per test. Returns
 * the spied callbacks the tests assert against (openFileViewer / onCloseFile /
 * onRightRailTabChange) alongside the render result.
 */
function renderWorkspace(
  initialOverrides: {
    conversationId?: string;
    contained?: boolean;
    width?: number;
    keyboardTarget?: boolean;
    rightRailTab?: RightRailTab | null;
    openPanels?: DefaultWorkspaceTab[];
    selectedFilePath?: string | null;
    openFiles?: string[];
    changedCount?: number;
    showGithubTab?: boolean;
    showContentSearch?: boolean;
    showFilesPanel?: boolean;
    showBrowserTab?: boolean;
    openTerminals?: string[];
    selectedTerminalKey?: string | null;
    maximized?: boolean;
    liveness?: SessionLiveness;
    pending?: boolean;
    open?: boolean;
    animateVisibility?: boolean;
    resizing?: boolean;
    inert?: boolean;
    mobileSideChatsOpen?: boolean;
    mobileFileTarget?: HTMLElement | null;
    onCommit?: ProfilerOnRenderCallback;
    queryClient?: QueryClient;
    initialPath?: string;
    observeLocation?: boolean;
    registerNavigationGuard?: (guard: FileNavigationGuard) => () => void;
    withHide?: boolean;
    permissionLevel?: number | null;
    /** Stands in for the mounted viewer's unsaved-edits check. */
    fileGuard?: FileNavigationGuard;
  } = {},
) {
  let overrides = initialOverrides;
  const openFileViewer = vi.fn();
  const onCloseFile = vi.fn();
  const onRightRailTabChange = vi.fn();
  const onClosePanel = vi.fn();
  const onReveal = vi.fn();
  const openTerminalTab = vi.fn();
  const onCloseTerminal = vi.fn();
  const onCloseTerminals = vi.fn();
  const onToggleMaximized = vi.fn();
  const onMobileSideChatsOpenChange = vi.fn();
  const queryClient =
    initialOverrides.queryClient ??
    new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onHide = vi.fn();
  const panel = () => (
    <TooltipProvider delayDuration={0}>
      <WorkspacePanel
        conversationId={overrides.conversationId ?? "conv_ws"}
        contained={overrides.contained}
        keyboardTarget={overrides.keyboardTarget}
        width={overrides.width ?? 360}
        open={overrides.open}
        animateVisibility={overrides.animateVisibility}
        resizing={overrides.resizing}
        inert={overrides.inert}
        handleProps={{
          tabIndex: 0,
          role: "separator",
          "aria-label": "Resize panel",
          onMouseDown: vi.fn(),
          onKeyDown: vi.fn(),
        }}
        rightRailTab={overrides.rightRailTab === undefined ? "files" : overrides.rightRailTab}
        onRightRailTabChange={onRightRailTabChange}
        openPanels={overrides.openPanels ?? []}
        onClosePanel={onClosePanel}
        showFilesPanel={overrides.showFilesPanel ?? true}
        showContentSearch={overrides.showContentSearch}
        showGithubTab={overrides.showGithubTab ?? false}
        showBrowserTab={overrides.showBrowserTab ?? false}
        onReveal={onReveal}
        onHide={overrides.withHide === false ? undefined : onHide}
        changedCount={overrides.changedCount ?? 0}
        subagentsWorking={0}
        agentCount={1}
        rootSessionId={null}
        selectedFilePath={overrides.selectedFilePath ?? null}
        mobileFileTarget={overrides.mobileFileTarget}
        openFiles={overrides.openFiles ?? []}
        openFileViewer={openFileViewer}
        onCloseFile={onCloseFile}
        onShowScopeView={vi.fn()}
        onCommentsOpenChange={vi.fn()}
        openTerminalTab={openTerminalTab}
        openTerminals={overrides.openTerminals ?? []}
        selectedTerminalKey={overrides.selectedTerminalKey ?? null}
        onCloseTerminal={onCloseTerminal}
        onCloseTerminals={onCloseTerminals}
        maximized={overrides.maximized ?? false}
        onToggleMaximized={onToggleMaximized}
        permissionLevel={overrides.permissionLevel ?? null}
        filesPanelSort={"recent" as ChangedSort}
        onSortChange={vi.fn()}
        filesPanelShowHidden={false}
        onShowHiddenChange={vi.fn()}
        liveness={overrides.liveness}
        pending={overrides.pending}
        mobileSideChatsOpen={overrides.mobileSideChatsOpen}
        onMobileSideChatsOpenChange={onMobileSideChatsOpenChange}
      />
    </TooltipProvider>
  );
  const tree = () =>
    initialOverrides.onCommit ? (
      <Profiler id="workspace" onRender={initialOverrides.onCommit}>
        <output data-testid="transcript-session">{overrides.conversationId ?? "conv_ws"}</output>
        {panel()}
      </Profiler>
    ) : (
      panel()
    );
  const fileViewerContext =
    initialOverrides.fileGuard || initialOverrides.registerNavigationGuard
      ? fileViewerContextWithGuard(
          initialOverrides.fileGuard ?? ((_path, _options, next) => next()),
          initialOverrides.registerNavigationGuard,
        )
      : null;
  let navigate: ((path: string) => void) | undefined;
  function LocationProbe() {
    navigate = useNavigate();
    const location = useLocation();
    return <output data-testid="location">{location.pathname + location.search}</output>;
  }
  // The panel reads session snapshots and renders router links.
  const Providers = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialOverrides.initialPath ?? "/"]}>
        {initialOverrides.observeLocation && <LocationProbe />}
        {fileViewerContext ? (
          <FileViewerContext.Provider value={fileViewerContext}>
            {children}
          </FileViewerContext.Provider>
        ) : (
          children
        )}
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(tree(), { wrapper: Providers });
  return {
    queryClient,
    navigate: (path: string) => navigate?.(path),
    rerender: (next: typeof overrides) => {
      overrides = { ...overrides, ...next };
      view.rerender(tree());
    },
    openFileViewer,
    onCloseFile,
    onRightRailTabChange,
    onClosePanel,
    onReveal,
    openTerminalTab,
    onCloseTerminal,
    onCloseTerminals,
    onToggleMaximized,
    onMobileSideChatsOpenChange,
    onHide,
    view,
  };
}

describe("WorkspacePanel render failures", () => {
  it.each([
    ["file", { selectedFilePath: "results.csv", openFiles: ["results.csv"] }],
    ["files", {}],
    ["search", { rightRailTab: "content-search", showContentSearch: true }],
    ["files", { selectedFilePath: "results.csv", openFiles: ["results.csv"] }],
    ["search", { selectedFilePath: "results.csv", showContentSearch: true }],
  ] satisfies [string, Parameters<typeof renderWorkspace>[0]][])(
    "contains a %s failure while keeping pane navigation available (%j)",
    (pane, overrides) => {
      const error = new Error("Workspace content failed");
      const suppressExpectedError = (event: ErrorEvent) => {
        if (event.error === error) event.preventDefault();
      };
      window.addEventListener("error", suppressExpectedError);
      vi.spyOn(console, "error").mockImplementation(() => {});
      paneRenders.mockImplementation((name) => {
        if (name === pane) throw error;
      });
      try {
        const { rerender, onRightRailTabChange } = renderWorkspace(overrides);
        expect(screen.getByRole("alert")).toHaveTextContent(
          "Unable to display this workspace pane.",
        );
        if (pane !== "file" && "selectedFilePath" in overrides) {
          expect(screen.getByTestId("file-viewer-stub")).toHaveTextContent("results.csv");
        }
        const changesTab = screen.getByRole("tab", { name: "Changes" });
        expect(changesTab).toBeEnabled();
        fireEvent.mouseDown(changesTab, { button: 0, ctrlKey: false });
        expect(onRightRailTabChange).toHaveBeenCalledWith("changes");

        paneRenders.mockReset();
        rerender({ rightRailTab: "changes", selectedFilePath: null });
        expect(screen.getByTestId("files-panel-stub")).toBeInTheDocument();
        if (pane === "search") rerender({ rightRailTab: "content-search" });
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      } finally {
        paneRenders.mockReset();
        window.removeEventListener("error", suppressExpectedError);
      }
    },
  );
});

describe("WorkspacePanel beside floating panes", () => {
  const gutter = () => document.querySelector<HTMLElement>("[data-workspace-rail-gutter-handle]");

  it("drags the docked rail from a band in the gutter, with one separator inside the rail", () => {
    floatingPanesMock.mockReturnValue(true);
    renderWorkspace({ open: true });
    const rail = document.querySelector('aside[aria-label="Workspace"]')!;
    expect(rail.nextElementSibling).toBe(gutter());
    expect(gutter()).toHaveAttribute("aria-hidden", "true");
    expect(gutter()!.style.right).toBe("355px");
    expect(screen.getAllByRole("separator", { name: "Resize panel", hidden: true })).toHaveLength(
      1,
    );
  });

  it.each([
    ["without floating panes", false, {}],
    ["full screen", true, { maximized: true }],
    ["in a grid cell", true, { contained: true }],
  ])("has no band %s", (_case, floating, overrides) => {
    floatingPanesMock.mockReturnValue(floating);
    renderWorkspace({ open: true, ...overrides });
    expect(gutter()).toBeNull();
  });
});

describe("WorkspacePanel surface presentation", () => {
  it("offers unpinned pages in + without requiring shell or browser support", () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { onRightRailTabChange } = renderWorkspace({ showGithubTab: true });

    expect(screen.queryByRole("tab", { name: "Changes" })).toBeNull();
    expect(screen.getByRole("tab", { name: "Agents 1" })).toHaveAttribute(
      "aria-keyshortcuts",
      workspaceTabAriaShortcut("2"),
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Pull Requests" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Files" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Changes" }));
    expect(onRightRailTabChange).toHaveBeenCalledWith("changes");
  });

  it("renders opened unpinned pages as closable tabs alongside files", () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { onClosePanel } = renderWorkspace({
      rightRailTab: "changes",
      openPanels: ["changes"],
      openFiles: ["README.md"],
    });

    expect(screen.getByRole("tab", { name: "Changes" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("files-panel-stub")).toHaveAttribute("data-flat-view", "true");
    requestSandboxWakeMock.mockClear();
    // An opened unpinned tab is a pick like a pinned one.
    fireEvent.click(screen.getByRole("tab", { name: "Changes" }));
    expect(requestSandboxWakeMock).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "Close Changes" }));
    expect(onClosePanel).toHaveBeenCalledWith("changes");
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Changes" })).toBeInTheDocument();
  });

  it("closes other tabs or all tabs of every kind from a tab's context menu", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { onClosePanel, onCloseFile, onCloseTerminals, openFileViewer, openTerminalTab } =
      renderWorkspace({
        rightRailTab: "changes",
        openPanels: ["changes"],
        openFiles: ["README.md", "notes.md"],
        openTerminals: ["terminal:zsh", "terminal:bash"],
      });

    fireEvent.contextMenu(screen.getByTitle("notes.md"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
    expect(onClosePanel).toHaveBeenCalledWith("changes");
    expect(onCloseFile.mock.calls).toEqual([["README.md"]]);
    // Shells close together behind one confirmation.
    expect(onCloseTerminals.mock.calls.map(([keys]) => keys)).toEqual([
      ["terminal:zsh", "terminal:bash"],
    ]);
    await waitFor(() => expect(openFileViewer).toHaveBeenCalledWith("notes.md"));

    onClosePanel.mockClear();
    onCloseFile.mockClear();
    onCloseTerminals.mockClear();
    // A shell's menu closes the other kinds too, then shows that shell.
    fireEvent.contextMenu(screen.getByTitle("zsh"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
    expect(onClosePanel).toHaveBeenCalledWith("changes");
    expect(onCloseFile.mock.calls).toEqual([["README.md"], ["notes.md"]]);
    expect(onCloseTerminals.mock.calls.map(([keys]) => keys)).toEqual([["terminal:bash"]]);
    await waitFor(() => expect(openTerminalTab).toHaveBeenCalledWith("terminal:zsh"));

    onCloseFile.mockClear();
    onCloseTerminals.mockClear();
    fireEvent.contextMenu(screen.getByTitle("bash"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close all tabs" }));
    expect(onCloseFile.mock.calls).toEqual([["README.md"], ["notes.md"]]);
    expect(onCloseTerminals.mock.calls.map(([keys]) => keys)).toEqual([
      ["terminal:zsh", "terminal:bash"],
    ]);
  });

  it("hides the rail when the user closes the last open tab", () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { rerender, onHide } = renderWorkspace({
      selectedFilePath: "README.md",
      openFiles: ["README.md"],
    });

    // Tabs leaving without a close, such as on a session switch, keep the rail.
    rerender({ conversationId: "conv_other", openFiles: [], selectedFilePath: null });
    expect(onHide).not.toHaveBeenCalled();

    rerender({ openFiles: ["README.md", "notes.md"], selectedFilePath: "README.md" });
    fireEvent.click(screen.getByRole("button", { name: "Close README.md" }));
    rerender({ openFiles: ["notes.md"], selectedFilePath: "notes.md" });
    expect(onHide).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Close notes.md" }));
    rerender({ openFiles: [], selectedFilePath: null });
    expect(onHide).toHaveBeenCalledOnce();
  });

  it("keeps the rail when the user closes the last file but a gadget is still open", () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    gadgetRailTabs.value = [{ key: "gadget:g1", label: "Board" }];
    try {
      const { rerender, onHide } = renderWorkspace({
        selectedFilePath: "README.md",
        openFiles: ["README.md"],
      });
      fireEvent.click(screen.getByRole("button", { name: "Close README.md" }));
      rerender({ openFiles: [], selectedFilePath: null });
      expect(onHide).not.toHaveBeenCalled();
    } finally {
      gadgetRailTabs.value = null;
    }
  });

  it("closes gadgets with Close all tabs, and hides the rail when the last gadget closes", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const close = vi.fn();
    const tabs = [{ key: "gadget:g1", label: "Board" }];
    gadgetRailTabs.state = { tabs, canClose: true, close };
    try {
      const { rerender, onHide } = renderWorkspace({
        selectedFilePath: "README.md",
        openFiles: ["README.md"],
      });
      fireEvent.contextMenu(screen.getByTitle("README.md"));
      fireEvent.click(await screen.findByRole("menuitem", { name: "Close all tabs" }));
      expect(close).toHaveBeenCalledWith("gadget:g1");
      gadgetRailTabs.state = { tabs: [], canClose: true, close };
      rerender({ openFiles: [], selectedFilePath: null });
      expect(onHide).toHaveBeenCalledOnce();

      // A lone gadget closed with its X hides the rail too.
      onHide.mockClear();
      close.mockClear();
      gadgetRailTabs.state = { tabs, canClose: true, close, selected: "gadget:g1" };
      rerender({ rightRailTab: "gadget" });
      fireEvent.click(screen.getByRole("button", { name: "Close Board" }));
      expect(close).toHaveBeenCalledWith("gadget:g1");
      gadgetRailTabs.state = { tabs: [], canClose: true, close, selected: null };
      rerender({});
      expect(onHide).toHaveBeenCalledOnce();
    } finally {
      gadgetRailTabs.state = null;
    }
  });

  it("runs a gadget once: in the rail on a desktop, only in its drawer on a phone", () => {
    let mounted = 0;
    function CountedGadget() {
      useEffect(() => {
        mounted += 1;
        return () => {
          mounted -= 1;
        };
      }, []);
      return <div data-testid="counted-gadget" />;
    }
    const rail = (mobileOpen: boolean) => ({
      tabs: [{ key: "gadget:g1", label: "Board" }],
      selected: "gadget:g1",
      loading: false,
      mobileOpen,
      render: () => <CountedGadget />,
    });
    gadgetRailTabs.state = rail(false);
    try {
      const { rerender } = renderWorkspace({
        rightRailTab: "gadget",
        openFiles: [],
        selectedFilePath: null,
      });
      expect(mounted).toBe(1);

      // On a phone the hidden rail keeps the selection but not a second runtime.
      isMobileMock.mockReturnValue(true);
      rerender({});
      expect(mounted).toBe(0);
      gadgetRailTabs.state = rail(true);
      rerender({});
      expect(mounted).toBe(1);
      gadgetRailTabs.state = rail(false);
      rerender({});
      expect(mounted).toBe(0);

      // Back on a desktop, the selected gadget shows in the rail again.
      isMobileMock.mockReturnValue(false);
      rerender({});
      expect(mounted).toBe(1);
    } finally {
      gadgetRailTabs.state = null;
    }
  });

  it("keeps the rail when Close other tabs keeps a pinned page", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { rerender, onCloseFile, onHide } = renderWorkspace({
      rightRailTab: "files",
      openFiles: ["README.md"],
    });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
    expect(onCloseFile).toHaveBeenCalledWith("README.md");
    rerender({ openFiles: [] });
    expect(onHide).not.toHaveBeenCalled();
  });

  it("hides the rail only for shells the user confirmed closing", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { rerender, onCloseTerminal, onCloseTerminals, onHide } = renderWorkspace({
      openTerminals: ["terminal:zsh"],
    });

    // Cancelled: the shell's later removal by the agent keeps the rail.
    fireEvent.click(screen.getByRole("button", { name: "Close zsh" }));
    expect(onCloseTerminal).toHaveBeenCalledOnce();
    rerender({ openTerminals: [] });
    expect(onHide).not.toHaveBeenCalled();

    // Confirmed but its kill failed: a bulk close may try it again, and its later
    // removal by the agent still keeps the rail.
    rerender({ openTerminals: ["terminal:zsh"] });
    fireEvent.click(screen.getByRole("button", { name: "Close zsh" }));
    const failed = onCloseTerminal.mock.calls[1][1] as ShellCloseCallbacks;
    failed.onConfirmed?.();
    failed.onFailed?.("terminal:zsh");
    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close all tabs" }));
    expect(onCloseTerminals.mock.calls.map(([keys]) => keys)).toEqual([["terminal:zsh"]]);
    rerender({ openTerminals: [] });
    expect(onHide).not.toHaveBeenCalled();

    rerender({ openTerminals: ["terminal:zsh"] });
    fireEvent.click(screen.getByRole("button", { name: "Close zsh" }));
    const confirmed = onCloseTerminal.mock.calls[2][1] as ShellCloseCallbacks;
    confirmed.onConfirmed?.();
    rerender({ openTerminals: [] });
    expect(onHide).toHaveBeenCalledOnce();
  });

  it("keeps the rail when the last tab leaves after an earlier tab was closed", () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { rerender, onHide } = renderWorkspace({
      openFiles: ["README.md"],
      openTerminals: ["terminal:zsh"],
    });

    fireEvent.click(screen.getByRole("button", { name: "Close README.md" }));
    rerender({ openFiles: [] });
    // The agent closing the remaining shell is not a user close.
    rerender({ openTerminals: [] });
    expect(onHide).not.toHaveBeenCalled();
  });

  it("names icon-only file and shell tabs once crowded tabs compact", () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    // A narrow strip whose tabs can't fit even at their narrowest labelled width.
    vi.spyOn(Element.prototype, "clientWidth", "get").mockImplementation(function (this: Element) {
      return this.hasAttribute("data-workspace-tabs-viewport") ? 100 : 0;
    });
    vi.spyOn(Element.prototype, "scrollWidth", "get").mockImplementation(function (this: Element) {
      return this.parentElement?.hasAttribute("data-workspace-tabs-viewport") ? 400 : 0;
    });
    renderWorkspace({
      selectedFilePath: "README.md",
      openFiles: ["README.md", "notes.md"],
      openTerminals: ["terminal:zsh"],
    });

    expect(document.querySelector("[data-compact]")).not.toBeNull();
    expect(screen.queryByText("notes.md")).toBeNull();
    expect(screen.getByRole("button", { name: "notes.md" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "zsh" })).toBeInTheDocument();
    // The active tab keeps its own name alongside its close button.
    expect(screen.getByRole("button", { name: "README.md" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Close README.md" })).toBeInTheDocument();
  });

  it("keeps an icon-only tab's name tooltip off its open tab menu", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    vi.spyOn(Element.prototype, "clientWidth", "get").mockImplementation(function (this: Element) {
      return this.hasAttribute("data-workspace-tabs-viewport") ? 100 : 0;
    });
    vi.spyOn(Element.prototype, "scrollWidth", "get").mockImplementation(function (this: Element) {
      return this.parentElement?.hasAttribute("data-workspace-tabs-viewport") ? 400 : 0;
    });
    renderWorkspace({ selectedFilePath: "README.md", openFiles: ["README.md", "notes.md"] });
    const tab = screen.getByRole("button", { name: "notes.md" });

    // A right-click as the pointer reaches the tab, before its name tooltip opens: the
    // tooltip would open over the menu's first item and take its click.
    fireEvent.pointerMove(tab.parentElement!, { pointerType: "mouse" });
    fireEvent.contextMenu(tab);
    expect(await screen.findByRole("menuitem", { name: "Close" })).toBeInTheDocument();
    await act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 10);
        }),
    );
    expect(screen.queryByRole("tooltip")).toBeNull();

    // With the menu closed, hovering the tab names it again.
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    fireEvent.pointerLeave(tab.parentElement!, { pointerType: "mouse" });
    fireEvent.pointerMove(tab.parentElement!, { pointerType: "mouse" });
    expect(await screen.findByRole("tooltip")).toHaveTextContent("notes.md");
  });

  it("keeps + available with no pinned pages and hides unavailable pages", () => {
    writePinnedWorkspaceTabs([]);
    renderWorkspace({ rightRailTab: null, showFilesPanel: false });

    expect(screen.queryByRole("tab")).toBeNull();
    expect(screen.queryByRole("button", { name: "Select panel" })).toBeNull();
    expect(screen.queryByTestId("files-panel-stub")).toBeNull();
    expect(screen.getByText("Open a Workspace tab from the + menu.")).toBeInTheDocument();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Agents" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Files" })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: "Pull Requests" })).toBeNull();
  });

  it.each(["tab", "conversation"])(
    "cancels a deferred search focus after changing %s",
    (changed) => {
      const { rerender } = renderWorkspace({
        showContentSearch: true,
        rightRailTab: "content-search",
        open: true,
        inert: true,
      });
      const chord = { code: "KeyF", ctrlKey: true, shiftKey: true };
      fireEvent.keyDown(window, chord);
      rerender(changed === "tab" ? { rightRailTab: "files" } : { conversationId: "other" });
      rerender({ rightRailTab: "content-search", inert: false });
      expect(screen.getByTestId("content-search-stub")).not.toHaveFocus();
      fireEvent.keyDown(window, chord);
      expect(screen.getByTestId("content-search-stub")).toHaveFocus();
    },
  );

  it.each([
    { showContentSearch: false },
    { showContentSearch: true, showFilesPanel: false },
    { showContentSearch: true, pending: true },
  ])("leaves the content-search shortcut alone when unavailable: %j", (overrides) => {
    const { onRightRailTabChange, onReveal } = renderWorkspace(overrides);
    expect(fireEvent.keyDown(window, { code: "KeyF", ctrlKey: true, shiftKey: true })).toBe(true);
    expect(onRightRailTabChange).not.toHaveBeenCalled();
    expect(onReveal).not.toHaveBeenCalled();
  });

  it("ignores content-search shortcuts on mobile and unrelated chords on desktop", () => {
    isMobileMock.mockReturnValue(true);
    const mobile = renderWorkspace({ showContentSearch: true });
    fireEvent.keyDown(window, { code: "KeyF", ctrlKey: true, shiftKey: true });
    expect(mobile.onReveal).not.toHaveBeenCalled();
    mobile.view.unmount();
    isMobileMock.mockReturnValue(false);
    const desktop = renderWorkspace({ showContentSearch: true });
    for (const modifiers of [
      { shiftKey: false },
      { altKey: true },
      { metaKey: true },
      { repeat: true },
      { isComposing: true },
    ]) {
      expect(
        fireEvent.keyDown(window, {
          code: "KeyF",
          ctrlKey: true,
          shiftKey: true,
          ...modifiers,
        }),
      ).toBe(true);
    }
    expect(desktop.onReveal).not.toHaveBeenCalled();
    expect(fireEvent.keyDown(window, { code: "KeyF", ctrlKey: true, shiftKey: true })).toBe(false);
    expect(desktop.onReveal).toHaveBeenCalledOnce();
    expect(desktop.onRightRailTabChange).toHaveBeenCalledWith("content-search");
  });

  it("gates content search and exposes it in the tab strip and panel picker", async () => {
    const disabled = renderWorkspace();
    expect(screen.queryByRole("tab", { name: "Content search" })).not.toBeInTheDocument();
    expect(screen.queryByTestId("content-search-stub")).not.toBeInTheDocument();
    disabled.view.unmount();
    const enabled = renderWorkspace({ showContentSearch: true, showGithubTab: true });
    expect(screen.getByTestId("content-search-stub")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Content search" }), {
      button: 0,
      ctrlKey: false,
    });
    expect(enabled.onRightRailTabChange).toHaveBeenCalledWith("content-search");
    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), {
      button: 0,
      ctrlKey: false,
    });
    const searchMenuItem = await screen.findByRole("menuitem", { name: "Content search" });
    enabled.onRightRailTabChange.mockClear();
    fireEvent.click(searchMenuItem);
    expect(enabled.onRightRailTabChange).toHaveBeenCalledWith("content-search");
    const searchTab = screen.getByRole("tab", { name: "Content search" });
    expect(searchTab).toHaveAttribute(
      "aria-keyshortcuts",
      expect.stringContaining(` ${workspaceTabAriaShortcut("5")}`),
    );
    enabled.onRightRailTabChange.mockClear();
    pressTabNumber(5);
    expect(enabled.onRightRailTabChange).toHaveBeenLastCalledWith("content-search");

    writePinnedWorkspaceTabs([]);
    enabled.rerender({ rightRailTab: "content-search" });
    expect(screen.getAllByRole("tab")).toHaveLength(1);
    expect(searchTab).toHaveAttribute(
      "aria-keyshortcuts",
      expect.stringContaining(` ${workspaceTabAriaShortcut("1")}`),
    );
    expect(screen.getByTestId("content-search-stub").parentElement).toHaveClass("flex");
  });

  it("sits flush to the window edge with a left divider, no floating card frame", () => {
    renderWorkspace();

    const panel = screen.getByRole("complementary", { name: "Workspace" });
    expect(panel).toHaveClass("md:border-l", "md:border-border");
    expect(panel).not.toHaveClass("md:m-2", "md:rounded-lg", "md:shadow-lg");
    expect(panel).toHaveClass("workspace-panel-motion", "md:overflow-hidden");
    expect(panel).toHaveAttribute("data-state", "open");
    expect(panel).not.toHaveAttribute("data-animate-visibility");
  });

  it("marks explicit visibility motion separately from resizing", () => {
    renderWorkspace({ open: false, animateVisibility: true, resizing: true, inert: true });

    const panel = document.querySelector('aside[aria-label="Workspace"]');
    expect(panel).not.toBeNull();
    expect(panel).toHaveAttribute("data-state", "closed");
    expect(panel).toHaveAttribute("data-animate-visibility", "true");
    expect(panel).toHaveAttribute("data-resizing", "true");
    expect(panel).toHaveAttribute("aria-hidden", "true");
    // A focusable closed rail lets Tab scroll the shell sideways.
    expect(panel).toHaveAttribute("inert");
  });

  it("presents the fixed pane tabs as compact icon controls with accessible labels", () => {
    renderWorkspace();

    const filesTab = screen.getByRole("tab", { name: "Files" });
    const changesTab = screen.getByRole("tab", { name: "Changes" });
    const agentsTab = screen.getByRole("tab", { name: "Agents 1" });
    // Icon-only tabs carry their accessible name (queried above) plus a hover
    // tooltip, never a native title attribute. Exact size/padding classes are
    // intentionally not asserted — brittle styling detail, not behaviour.
    expect(filesTab).not.toHaveAttribute("title");
    expect(changesTab).not.toHaveAttribute("title");
    expect(agentsTab).not.toHaveAttribute("title");
  });

  it.each([
    ["files", ["Files", "Changes", "Pull Requests", "Agents 1"]],
    ["changes", ["Changes", "Files", "Pull Requests", "Agents 1"]],
    ["github", ["Pull Requests", "Files", "Changes", "Agents 1"]],
    ["subagents", ["Agents 1", "Files", "Changes", "Pull Requests"]],
  ] as const)("places the %s default first without reordering the remaining tabs", (tab, order) => {
    writeDefaultWorkspaceTab(tab);
    renderWorkspace({ showGithubTab: true, showBrowserTab: true, rightRailTab: "files" });

    expect(screen.getAllByRole("tab").map((item) => item.getAttribute("aria-label"))).toEqual(
      order,
    );
    expect(screen.getByRole("tab", { name: "Files" })).toHaveAttribute("aria-selected", "true");
  });

  it("moves keyboard focus through the displayed order", async () => {
    writeDefaultWorkspaceTab("changes");
    const { onRightRailTabChange } = renderWorkspace({
      showGithubTab: true,
      rightRailTab: "changes",
    });

    fireEvent.keyDown(screen.getByRole("tab", { name: "Changes" }), { key: "ArrowRight" });

    await waitFor(() => expect(screen.getByRole("tab", { name: "Files" })).toHaveFocus());
    expect(onRightRailTabChange).toHaveBeenCalledWith("files");
  });

  it("asks to wake the sandbox when Files, Changes or Pull Requests is picked, not Agents", () => {
    requestSandboxWakeMock.mockClear();
    writeDefaultWorkspaceTab("changes");
    renderWorkspace({ showGithubTab: true, showBrowserTab: true, rightRailTab: "changes" });

    expect(pressTabNumber(2)).toBe(false);
    expect(requestSandboxWakeMock).toHaveBeenCalledTimes(1);
    expect(pressTabNumber(4)).toBe(false);
    expect(requestSandboxWakeMock).toHaveBeenCalledTimes(1);
    expect(pressTabNumber(1)).toBe(false);
    expect(requestSandboxWakeMock).toHaveBeenCalledTimes(2);
    // Pull Requests also loads its details from the host.
    expect(pressTabNumber(3)).toBe(false);
    expect(requestSandboxWakeMock).toHaveBeenCalledTimes(3);
  });

  it("selects fixed tabs by their visible number from anywhere, revealing the rail", () => {
    writeDefaultWorkspaceTab("changes");
    const { onRightRailTabChange, onReveal } = renderWorkspace({
      showGithubTab: true,
      showBrowserTab: true,
      rightRailTab: "changes",
    });
    const changes = screen.getByRole("tab", { name: "Changes" });

    expect(changes).toHaveAttribute("aria-keyshortcuts", workspaceTabAriaShortcut("1"));
    expect(screen.getByRole("tab", { name: "Files" })).toHaveAttribute(
      "aria-keyshortcuts",
      workspaceTabAriaShortcut("2"),
    );
    expect(screen.getByRole("tab", { name: "Agents 1" })).toHaveAttribute(
      "aria-keyshortcuts",
      workspaceTabAriaShortcut("4"),
    );

    expect(pressTabNumber(2)).toBe(false);
    // No fifth fixed tab: the key passes through.
    expect(pressTabNumber(5)).toBe(true);
    expect(pressTabNumber(4)).toBe(false);
    // A bare digit types as usual.
    fireEvent.keyDown(changes, { key: "3", code: "Digit3" });

    expect(onRightRailTabChange).toHaveBeenNthCalledWith(1, "files");
    expect(onRightRailTabChange).toHaveBeenNthCalledWith(2, "subagents");
    expect(onRightRailTabChange).toHaveBeenCalledTimes(2);
    expect(onReveal).toHaveBeenCalledTimes(2);
  });

  it.each([
    { cell: "selected", keyboardTarget: true, calls: 1 },
    { cell: "unselected", keyboardTarget: false, calls: 0 },
  ])("picks a fixed tab by number in a grid's $cell cell only", ({ keyboardTarget, calls }) => {
    writeDefaultWorkspaceTab("changes");
    const { onRightRailTabChange, onReveal } = renderWorkspace({
      contained: true,
      keyboardTarget,
      open: false,
      rightRailTab: "changes",
    });

    expect(pressTabNumber(2)).toBe(calls === 0);
    expect(onRightRailTabChange).toHaveBeenCalledTimes(calls);
    expect(onReveal).toHaveBeenCalledTimes(calls);
  });

  it("compresses numeric positions around unavailable permanent tabs", () => {
    writeDefaultWorkspaceTab("github");
    const { onRightRailTabChange } = renderWorkspace({ showGithubTab: false });
    const files = screen.getByRole("tab", { name: "Files" });

    expect(files).toHaveAttribute("aria-keyshortcuts", workspaceTabAriaShortcut("1"));
    expect(screen.getByRole("tab", { name: "Changes" })).toHaveAttribute(
      "aria-keyshortcuts",
      workspaceTabAriaShortcut("2"),
    );
    expect(screen.getByRole("tab", { name: "Agents 1" })).toHaveAttribute(
      "aria-keyshortcuts",
      workspaceTabAriaShortcut("3"),
    );

    pressTabNumber(3);
    expect(onRightRailTabChange).toHaveBeenCalledWith("subagents");
  });

  it("keeps the remaining order when the default tab is unavailable", () => {
    writeDefaultWorkspaceTab("github");
    renderWorkspace({ showGithubTab: false });

    expect(screen.getAllByRole("tab").map((tab) => tab.getAttribute("aria-label"))).toEqual([
      "Files",
      "Changes",
      "Agents 1",
    ]);
  });

  it("shows inert workspace chrome while a temporary session is pending", () => {
    renderWorkspace({ pending: true });

    for (const name of ["Files", "Changes", "Pull Requests", "Agents"]) {
      expect(screen.getByRole("tab", { name: new RegExp(name) })).toBeDisabled();
    }
    expect(screen.getByText("Starting workspace…")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Open new" })).toBeNull();
    expect(screen.queryByTestId("files-panel-stub")).toBeNull();
    expect(screen.queryByTestId("file-viewer-stub")).toBeNull();
    expect(screen.queryByTestId("subagents-stub")).toBeNull();
    expect(useCreateTerminalMock).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Full screen" })).toBeDisabled();
    expect(screen.getByRole("separator", { name: "Resize panel" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.getByRole("separator", { name: "Resize panel" })).toHaveAttribute(
      "tabindex",
      "-1",
    );
  });

  it("has no static Shells nav tab — shells open only as closable soft tabs", () => {
    renderWorkspace({ openTerminals: [] });
    expect(screen.queryByRole("tab", { name: /shells/i })).toBeNull();
  });

  it("badges the Changes tab (not Files) with the changed-file count", () => {
    renderWorkspace({ changedCount: 3 });

    // The changed-file count moved from the old single Files tab to Changes;
    // Files carries no count.
    expect(screen.getByRole("tab", { name: "Changes 3 changed" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Files" })).toBeInTheDocument();
  });

  it.each([
    { tabName: "Files", tooltip: "Files", shortcut: "1" },
    { tabName: "Changes", tooltip: "Changes", shortcut: "2" },
    { tabName: "Agents 1", tooltip: "Agents", shortcut: "3" },
  ])(
    "explains the $tabName pane icon and its number with a hover tooltip",
    async ({ tabName, tooltip, shortcut }) => {
      renderWorkspace();

      const tab = screen.getByRole("tab", { name: tabName });
      fireEvent.pointerMove(tab.parentElement!, { pointerType: "mouse" });
      const tip = await screen.findByRole("tooltip");
      expect(tip).toHaveTextContent(tooltip);
      expect(
        Array.from(tip.querySelectorAll('[data-slot="kbd"]')).map((key) => key.textContent),
      ).toEqual(workspaceTabShortcutKeys(shortcut));
    },
  );
});

describe("WorkspacePanel open-file tabs", () => {
  it("renders a tab per open file labeled by basename, next to the fixed Files tab", () => {
    renderWorkspace({ openFiles: ["src/App.tsx", "docs/README.md"] });

    // The fixed Files tab and one file tab per open file (by basename, not the
    // full path). A failure means the strip didn't iterate openFiles or used
    // the full path instead of the basename.
    expect(screen.getByRole("tab", { name: /files/i })).toBeInTheDocument();
    expect(screen.getByText("App.tsx")).toBeInTheDocument();
    expect(screen.getByText("README.md")).toBeInTheDocument();
  });

  it("renders no file tabs when none are open", () => {
    renderWorkspace({ openFiles: [] });

    // No open files → no per-tab close buttons. A failure means the strip
    // rendered for an empty list.
    expect(screen.queryByRole("button", { name: /^Close / })).toBeNull();
  });

  it("marks the active file tab and leaves the Files tab inactive", () => {
    renderWorkspace({
      openFiles: ["src/App.tsx", "docs/README.md"],
      selectedFilePath: "docs/README.md",
    });

    // The active file's tab carries aria-current; the other does not. Located
    // via the uniquely-labeled close button since the basename text also
    // appears in the FileViewer stub.
    const readmeTab = screen
      .getByRole("button", { name: "Close README.md" })
      .closest("[role='button']");
    const appTab = screen.getByRole("button", { name: "Close App.tsx" }).closest("[role='button']");
    expect(readmeTab).toHaveAttribute("aria-current", "true");
    expect(appTab).toHaveAttribute("aria-current", "false");

    // With a file active the radix value is a sentinel, so the fixed Files tab
    // must read inactive — otherwise both "Files" and the file tab would look
    // selected at once (the bug the sentinel prevents).
    expect(screen.getByRole("tab", { name: /files/i })).toHaveAttribute("data-state", "inactive");
  });

  it("shows the Files tab as active when no file is selected", () => {
    renderWorkspace({ rightRailTab: "files", selectedFilePath: null });

    // No file selected on the Files tab → the fixed Files trigger is the active
    // selection. A failure means the sentinel leaked into the no-file case.
    expect(screen.getByRole("tab", { name: /files/i })).toHaveAttribute("data-state", "active");
  });

  it("activates a file via openFileViewer when its tab body is clicked", () => {
    const { openFileViewer } = renderWorkspace({
      openFiles: ["src/App.tsx", "docs/README.md"],
    });

    fireEvent.click(screen.getByText("README.md"));

    // Clicking the tab body opens that file. A failure means the row's onClick
    // isn't wired to openFileViewer with the tab's full path.
    expect(openFileViewer).toHaveBeenCalledWith("docs/README.md");
  });

  it("closes a file via onCloseFile (and does not also open it) when the x is clicked", () => {
    const { openFileViewer, onCloseFile } = renderWorkspace({
      openFiles: ["src/App.tsx", "docs/README.md"],
    });

    fireEvent.click(screen.getByRole("button", { name: "Close App.tsx" }));

    // The x closes exactly that file and must not also activate it
    // (stopPropagation), or closing would race with a selection.
    expect(onCloseFile).toHaveBeenCalledWith("src/App.tsx");
    expect(openFileViewer).not.toHaveBeenCalled();
  });

  it("asks the open file's viewer before its x or middle click closes it", () => {
    const allowClose: (() => void)[] = [];
    const fileGuard = vi.fn<FileNavigationGuard>((_path, _options, commit) => {
      allowClose.push(commit);
    });
    const { onCloseFile } = renderWorkspace({
      openFiles: ["src/App.tsx", "docs/README.md"],
      selectedFilePath: "src/App.tsx",
      fileGuard,
    });

    // A tab in the background has no editor mounted, so nothing can be lost.
    fireEvent.click(screen.getByRole("button", { name: "Close README.md" }));
    expect(fileGuard).not.toHaveBeenCalled();
    expect(onCloseFile).toHaveBeenCalledWith("docs/README.md");

    fireEvent.click(screen.getByRole("button", { name: "Close App.tsx" }));
    const appTab = screen.getByRole("button", { name: "Close App.tsx" }).closest("[role='button']");
    fireEvent(appTab!, new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    expect(fileGuard).toHaveBeenCalledTimes(2);
    expect(fileGuard).toHaveBeenCalledWith(null, undefined, expect.any(Function));
    expect(onCloseFile).not.toHaveBeenCalledWith("src/App.tsx");
    act(() => allowClose[0]!());
    expect(onCloseFile).toHaveBeenCalledWith("src/App.tsx");
  });
});

describe("WorkspacePanel hidden session handoff", () => {
  beforeEach(() => {
    vi.useFakeTimers({
      toFake: ["setTimeout", "clearTimeout", "requestAnimationFrame", "cancelAnimationFrame"],
    });
  });
  afterEach(() => vi.useRealTimers());

  it.each([
    ["collapsed", { open: false }, false],
    ["inert", { open: true, inert: true }, false],
    ["zero width", { open: true, width: 0 }, false],
    ["mobile", { open: true }, true],
  ] as const)(
    "unmounts %s content in the switch commit and mounts it after paint",
    (_name, visibility, mobile) => {
      isMobileMock.mockReturnValue(mobile);
      const commits: (string | null)[][] = [];
      const { rerender } = renderWorkspace({
        ...visibility,
        conversationId: "conv_a",
        selectedFilePath: "notes.md",
        onCommit: () =>
          commits.push([
            screen.getByTestId("transcript-session").textContent,
            screen.queryByTestId("file-viewer-stub")?.getAttribute("data-session") ?? null,
          ]),
      });
      commits.length = 0;
      paneRenders.mockClear();
      rerender({ conversationId: "conv_b", selectedFilePath: "current.md" });
      expect(commits[0]).toEqual(["conv_b", null]);
      expect(screen.queryByTestId("files-panel-stub")).toBeNull();
      expect(paneRenders).not.toHaveBeenCalledWith("file", "conv_b");
      act(() => vi.advanceTimersToNextFrame());
      expect(screen.queryByTestId("file-viewer-stub")).toBeNull();
      act(() => vi.runOnlyPendingTimers());
      expect(commits.at(-1)).toEqual(["conv_b", "conv_b"]);
    },
  );

  it.each(["conv_c", "conv_a"])("cancels the intermediate handoff when switching to %s", (next) => {
    const { rerender } = renderWorkspace({
      open: false,
      conversationId: "conv_a",
      selectedFilePath: "notes.md",
    });
    paneRenders.mockClear();
    rerender({ conversationId: "conv_b" });
    act(() => vi.advanceTimersToNextFrame());
    rerender({ conversationId: next });
    expect(screen.queryByTestId("file-viewer-stub")).toBeNull();
    act(() => vi.advanceTimersToNextFrame());
    act(() => vi.runOnlyPendingTimers());
    expect(paneRenders).not.toHaveBeenCalledWith("file", "conv_b");
    expect(screen.getByTestId("file-viewer-stub")).toHaveAttribute("data-session", next);
  });

  it.each(["rail", "mobile overlay"])(
    "reveals the current session synchronously in the %s",
    (surface) => {
      const mobile = surface === "mobile overlay";
      isMobileMock.mockReturnValue(mobile);
      const target = document.createElement("div");
      document.body.appendChild(target);
      try {
        const commits: (string | null)[][] = [];
        const { rerender } = renderWorkspace({
          open: false,
          conversationId: "conv_a",
          selectedFilePath: "notes.md",
          onCommit: () =>
            commits.push([
              screen.getByTestId("transcript-session").textContent,
              screen.queryByTestId("file-viewer-stub")?.getAttribute("data-session") ?? null,
            ]),
        });
        rerender({ conversationId: "conv_b", selectedFilePath: "current.md" });
        act(() => vi.advanceTimersToNextFrame());
        commits.length = 0;
        rerender(mobile ? { mobileFileTarget: target } : { open: true });
        expect(commits[0]).toEqual(["conv_b", "conv_b"]);
        expect(screen.getByTestId("file-viewer-stub")).toHaveTextContent("current.md");
        act(() => vi.runOnlyPendingTimers());
        expect(screen.getByTestId("file-viewer-stub")).toHaveAttribute("data-session", "conv_b");
      } finally {
        target.remove();
      }
    },
  );

  it("keeps visible switches and same-session collapse and updates immediate", () => {
    const { rerender } = renderWorkspace({
      conversationId: "conv_a",
      selectedFilePath: "notes.md",
    });
    const viewer = screen.getByTestId("file-viewer-stub");
    viewer.scrollTop = 120;
    rerender({ open: false });
    rerender({ open: true });
    expect(screen.getByTestId("file-viewer-stub")).toBe(viewer);
    expect(viewer.scrollTop).toBe(120);
    rerender({ conversationId: "conv_b" });
    expect(viewer).toHaveAttribute("data-session", "conv_b");
    rerender({ open: false, selectedFilePath: "current.md" });
    expect(viewer).toHaveTextContent("current.md");
  });

  it("removes the previous mobile overlay in the switch commit", () => {
    isMobileMock.mockReturnValue(true);
    const target = document.createElement("div");
    document.body.appendChild(target);
    try {
      const { rerender } = renderWorkspace({
        conversationId: "conv_a",
        selectedFilePath: "notes.md",
        mobileFileTarget: target,
      });
      expect(within(target).getByTestId("file-viewer-stub")).toBeInTheDocument();
      rerender({ conversationId: "conv_b", selectedFilePath: null });
      expect(within(target).queryByTestId("file-viewer-stub")).toBeNull();
    } finally {
      target.remove();
    }
  });

  it("removes the previous viewer's URL and Escape effects during a hidden switch", () => {
    useRealFileViewer.current = true;
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    queryClient.setQueryData(["workspace-changed-files", "conv_a"], {
      available: true,
      data: [{ path: "notes.md", name: "notes.md", status: "modified", bytes: 10 }],
    });
    const { rerender, navigate, onCloseFile } = renderWorkspace({
      queryClient,
      open: false,
      conversationId: "conv_a",
      selectedFilePath: "notes.md",
      openFiles: ["notes.md"],
      initialPath: "/c/conv_a?diff=1",
      observeLocation: true,
    });
    expect(screen.getByTestId("file-viewer")).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Exit diff view", hidden: true }).length,
    ).toBeGreaterThan(0);
    act(() => {
      navigate("/c/conv_b?keep=1");
      rerender({
        conversationId: "conv_b",
        selectedFilePath: "current.md",
        openFiles: ["current.md"],
      });
    });
    expect(screen.queryByTestId("file-viewer")).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent("/c/conv_b?keep=1");
    expect(screen.getByTestId("location")).not.toHaveTextContent("diff=");
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onCloseFile).not.toHaveBeenCalled();
  });

  it("does not defer a dirty viewer or drop its beforeunload and navigation guards", () => {
    useRealFileViewer.current = true;
    let guard: FileNavigationGuard | undefined;
    const registerNavigationGuard = (next: FileNavigationGuard) => {
      guard = next;
      return () => {
        if (guard === next) guard = undefined;
      };
    };
    const { rerender } = renderWorkspace({
      open: false,
      conversationId: "conv_a",
      selectedFilePath: "notes.md",
      registerNavigationGuard,
    });
    const viewer = screen.getByTestId("file-viewer");
    const draft = screen.getByRole("textbox", { name: "File draft", hidden: true });
    fireEvent.change(draft, { target: { value: "Unsaved draft" } });
    const beforeUnload = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };
    expect(beforeUnload()).toBe(true);
    rerender({ conversationId: "conv_b" });
    expect(screen.getByTestId("file-viewer")).toBe(viewer);
    expect(draft).toHaveValue("Unsaved draft");
    expect(beforeUnload()).toBe(true);
    const navigate = vi.fn();
    act(() => guard!(null, undefined, navigate));
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(navigate).not.toHaveBeenCalled();
    expect(draft).toHaveValue("Unsaved draft");
  });

  it("does not unmount when an edit and session switch are batched", () => {
    useRealFileViewer.current = true;
    const { rerender } = renderWorkspace({
      open: false,
      conversationId: "conv_a",
      selectedFilePath: "notes.md",
    });
    const draft = screen.getByRole("textbox", { name: "File draft", hidden: true });
    act(() => {
      fireEvent.change(draft, { target: { value: "Unsaved draft" } });
      rerender({ conversationId: "conv_b" });
    });
    expect(screen.getByRole("textbox", { name: "File draft", hidden: true })).toBe(draft);
    expect(draft).toHaveValue("Unsaved draft");
  });

  it("preserves an unsent gadget comment across a hidden switch", () => {
    gadgetRailTabs.state = {
      tabs: [{ key: "gadget:g1", label: "Board" }],
      selected: "gadget:g1",
      loading: false,
      render: () => (
        <CommentsPanel
          key="g1"
          comments={[]}
          addressedComments={[]}
          activeSelection={{ start_index: 0, end_index: 0, anchor_content: "Selection" }}
          onAddComment={vi.fn()}
          onAddressAll={vi.fn()}
          onEditComment={vi.fn()}
          onDeleteComment={vi.fn()}
          onClickComment={vi.fn()}
          canAddress={false}
          addressPending={false}
        />
      ),
    };
    try {
      const { rerender } = renderWorkspace({
        conversationId: "conv_a",
        rightRailTab: "gadget",
      });
      const draft = screen.getByPlaceholderText("Add a comment…");
      fireEvent.change(draft, { target: { value: "Unsent gadget comment" } });
      rerender({ open: false });
      rerender({ conversationId: "conv_b" });
      expect(screen.getByPlaceholderText("Add a comment…")).toBe(draft);
      rerender({ open: true });
      expect(draft).toHaveValue("Unsent gadget comment");
    } finally {
      gadgetRailTabs.state = null;
    }
  });

  it("switches synchronously into and away from a hidden gadget", () => {
    gadgetRailTabs.state = {
      tabs: [{ key: "gadget:g1", label: "Board" }],
      selected: "gadget:g1",
      loading: false,
      render: () => <div data-testid="gadget" />,
    };
    try {
      const { rerender } = renderWorkspace({
        conversationId: "conv_a",
        rightRailTab: "gadget",
        open: false,
      });
      expect(screen.getByTestId("gadget")).toBeInTheDocument();
      rerender({ conversationId: "conv_b", rightRailTab: "files", selectedFilePath: "notes.md" });
      expect(screen.getByTestId("file-viewer-stub")).toHaveAttribute("data-session", "conv_b");
      rerender({ conversationId: "conv_c", rightRailTab: "gadget", selectedFilePath: null });
      expect(screen.getByTestId("gadget")).toBeInTheDocument();
    } finally {
      gadgetRailTabs.state = null;
    }
  });

  it("does not defer an open comment draft", () => {
    useRealFileViewer.current = true;
    const { rerender } = renderWorkspace({
      open: false,
      conversationId: "conv_a",
      selectedFilePath: "notes.md",
    });
    fireEvent.click(screen.getByRole("button", { name: "Select text", hidden: true }));
    const draft = screen.getByPlaceholderText("Add a comment…");
    fireEvent.change(draft, { target: { value: "Unsent comment" } });
    rerender({ conversationId: "conv_b" });
    expect(screen.getByPlaceholderText("Add a comment…")).toBe(draft);
    expect(draft).toHaveValue("Unsent comment");
    fireEvent.click(screen.getAllByRole("button", { name: "Hide comments", hidden: true })[0]!);
    rerender({ conversationId: "conv_c" });
    expect(screen.queryByTestId("file-viewer")).toBeNull();
  });
});

describe("WorkspacePanel content area", () => {
  it("keeps the file editor open while disabling media in the collapsed rail", () => {
    renderWorkspace({ open: false, selectedFilePath: "notes.md" });
    expect(screen.getByTestId("file-viewer-stub")).toHaveAttribute("data-open", "true");
    expect(screen.getByTestId("file-viewer-stub")).toHaveAttribute("data-media-active", "false");
  });

  it("keeps the FilesPanel mounted but hidden behind the active file", () => {
    const { rerender } = renderWorkspace({
      openFiles: ["src/App.tsx"],
      selectedFilePath: null,
    });
    const panel = screen.getByTestId("files-panel-stub");
    expect(panel.parentElement).not.toHaveClass("invisible");

    rerender({ selectedFilePath: "src/App.tsx" });
    // The viewer owns the slot; the scope panel stays mounted (same node, so
    // tree state survives) inside an invisible wrapper.
    expect(screen.getByTestId("file-viewer-stub")).toHaveTextContent("src/App.tsx");
    expect(screen.getByTestId("files-panel-stub")).toBe(panel);
    expect(panel.parentElement).toHaveClass("invisible");

    rerender({ selectedFilePath: null });
    expect(screen.getByTestId("files-panel-stub")).toBe(panel);
    expect(panel.parentElement).not.toHaveClass("invisible");
  });

  it("renders the FilesPanel tree scope when no file is active on the Files tab", () => {
    renderWorkspace({ rightRailTab: "files", selectedFilePath: null });

    // No active file → the scope view owns the content slot and the viewer is
    // unmounted. The Files tab pins the panel to the full folder tree.
    const panel = screen.getByTestId("files-panel-stub");
    expect(panel).toHaveAttribute("data-flat-view", "false");
    expect(screen.queryByTestId("file-viewer-stub")).toBeNull();
  });

  it("renders the FilesPanel changed-only scope on the Changes tab", () => {
    renderWorkspace({ rightRailTab: "changes", selectedFilePath: null });

    // The Changes tab pins the same panel to the changed-files-only flat list.
    expect(screen.getByTestId("files-panel-stub")).toHaveAttribute("data-flat-view", "true");
    expect(screen.queryByTestId("file-viewer-stub")).toBeNull();
  });
});

describe("WorkspacePanel shell tabs", () => {
  const term = {
    id: "terminal_zsh_s1",
    name: "zsh",
    session: "u-g9qopr",
    running: true,
  };
  const termKey = "terminal:terminal_zsh_s1";

  it("renders a tab per open shell labeled by name · session", () => {
    useTerminalsMock.mockReturnValue({ terminals: [term], isLoading: false, error: null });
    renderWorkspace({ openTerminals: [termKey] });

    // The label resolves through the terminals cache (name · session), not the
    // raw tab key. A failure means the strip didn't render or didn't resolve
    // the label.
    expect(screen.getByText("zsh · u-g9qopr")).toBeInTheDocument();
  });

  it("sizes shell tab pills to the same 24px height as file tabs", () => {
    useTerminalsMock.mockReturnValue({ terminals: [term], isLoading: false, error: null });
    renderWorkspace({
      openFiles: ["src/App.tsx"],
      openTerminals: [termKey],
    });

    const fileTab = screen.getByText("App.tsx").closest("[role='button']");
    const shellTab = screen.getByText("zsh · u-g9qopr").closest("[role='button']");
    expect(fileTab).toHaveClass("h-[24px]");
    expect(shellTab).toHaveClass("h-[24px]");
    expect(shellTab).not.toHaveClass("h-[32px]");
  });

  it("surfaces the active shell's xterm in the content slot", async () => {
    useTerminalsMock.mockReturnValue({ terminals: [term], isLoading: false, error: null });
    const { rerender } = renderWorkspace({
      showContentSearch: true,
      rightRailTab: "content-search",
      openTerminals: [termKey],
      selectedTerminalKey: termKey,
    });

    // The selected shell tab owns the single content slot — its terminal id is
    // attached, and neither the files scope view nor a file viewer mounts.
    // findByTestId waits for the lazy TerminalView chunk to resolve through
    // its Suspense boundary.
    expect(await screen.findByTestId("terminal-view-stub")).toHaveTextContent("terminal_zsh_s1");
    expect(screen.queryByTestId("files-panel-stub")).toBeNull();
    expect(screen.queryByTestId("file-viewer-stub")).toBeNull();
    expect(screen.getByTestId("content-search-stub").parentElement).toHaveClass("hidden");
    rerender({ openTerminals: [] });
    expect(screen.getByTestId("content-search-stub").parentElement).toHaveClass("flex");
    fireEvent.keyDown(window, { code: "KeyF", ctrlKey: true, shiftKey: true });
    expect(screen.getByTestId("content-search-stub")).toHaveFocus();
    rerender({ openTerminals: [termKey] });
    expect(await screen.findByTestId("terminal-view-stub")).toHaveTextContent("terminal_zsh_s1");
    expect(screen.getByTestId("content-search-stub").parentElement).toHaveClass("hidden");
  });

  it("shows a selected shell over an open file, and the file while its terminal is missing", async () => {
    useTerminalsMock.mockReturnValue({ terminals: [term], isLoading: false, error: null });
    const { rerender } = renderWorkspace({
      rightRailTab: "files",
      selectedFilePath: "src/App.tsx",
      selectedTerminalKey: termKey,
      openTerminals: [termKey],
    });
    expect(await screen.findByTestId("terminal-view-stub")).toHaveTextContent("terminal_zsh_s1");
    expect(screen.queryByTestId("file-viewer-stub")).toBeNull();

    rerender({ openTerminals: [] });
    expect(screen.queryByTestId("terminal-view-stub")).toBeNull();
    expect(screen.getByTestId("file-viewer-stub")).toHaveTextContent("src/App.tsx");
  });

  it("keeps the Files tab panel mounted but hidden behind the active shell", async () => {
    useTerminalsMock.mockReturnValue({ terminals: [term], isLoading: false, error: null });
    const { rerender } = renderWorkspace({ rightRailTab: "files", openTerminals: [termKey] });
    const panel = screen.getByTestId("files-panel-stub");

    rerender({ selectedTerminalKey: termKey });
    expect(await screen.findByTestId("terminal-view-stub")).toBeInTheDocument();
    expect(screen.getByTestId("files-panel-stub")).toBe(panel);
    expect(panel.parentElement).toHaveClass("invisible");
  });

  it("activates a shell via openTerminalTab when its tab body is clicked", () => {
    useTerminalsMock.mockReturnValue({ terminals: [term], isLoading: false, error: null });
    const { openTerminalTab } = renderWorkspace({
      openTerminals: [termKey],
    });

    fireEvent.click(screen.getByText("zsh · u-g9qopr"));

    expect(openTerminalTab).toHaveBeenCalledWith(termKey);
  });

  it("closes a shell via onCloseTerminal (and does not also open it) when the x is clicked", () => {
    useTerminalsMock.mockReturnValue({ terminals: [term], isLoading: false, error: null });
    const { openTerminalTab, onCloseTerminal } = renderWorkspace({
      openTerminals: [termKey],
    });

    fireEvent.click(screen.getByRole("button", { name: "Close zsh · u-g9qopr" }));

    expect(onCloseTerminal).toHaveBeenCalledWith(termKey, expect.any(Object));
    expect(openTerminalTab).not.toHaveBeenCalled();
  });

  it("keeps the static nav tabs inactive while a shell tab is active", () => {
    useTerminalsMock.mockReturnValue({ terminals: [term], isLoading: false, error: null });
    renderWorkspace({
      openTerminals: [termKey],
      selectedTerminalKey: termKey,
    });

    // The sentinel value must deselect every static trigger so a shell tab and
    // e.g. the Files tab never look selected at once.
    expect(screen.getByRole("tab", { name: /files/i })).toHaveAttribute("data-state", "inactive");
  });

  it("keeps an active shell selected when the last background browser closes", async () => {
    writeSessionWorkspaceState("conv_ws", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    useTerminalsMock.mockReturnValue({ terminals: [term], isLoading: false, error: null });
    const { onRightRailTabChange } = renderWorkspace({
      showBrowserTab: true,
      rightRailTab: "browser",
      openTerminals: [termKey],
      selectedTerminalKey: termKey,
    });

    fireEvent.click(screen.getByRole("button", { name: "Close Browser 1" }));

    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "Browser 1" })).not.toBeInTheDocument(),
    );
    expect(onRightRailTabChange).not.toHaveBeenCalled();
    expect(await screen.findByTestId("terminal-view-stub")).toHaveTextContent("terminal_zsh_s1");
  });
});

describe('WorkspacePanel "+" new-tab menu', () => {
  const declaresShell = () =>
    useSessionAgentMock.mockReturnValue({ data: { terminals: ["zsh"] } } as unknown as ReturnType<
      typeof useSessionAgent
    >);

  it("is hidden when the agent has no terminal access", () => {
    // No declared terminals (default mock: data undefined) → nothing to open.
    renderWorkspace({ showBrowserTab: false });
    expect(screen.queryByRole("button", { name: "Open new" })).toBeNull();
  });

  it("shows the Shell shortcut, and no Browser chord without the desktop menu's ⌘T", async () => {
    declaresShell();
    renderWorkspace({ showBrowserTab: true });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    const browser = await screen.findByRole("menuitem", { name: "Browser" });
    const shell = screen.getByRole("menuitem", { name: /shell \(zsh\)/i });
    const keycaps = (item: HTMLElement) =>
      Array.from(item.querySelectorAll("kbd"), (key) => key.textContent);

    expect(keycaps(browser)).toEqual([]);
    expect(keycaps(shell)).toEqual(["Ctrl", "`"]);
  });

  it("shows the desktop menu's New Browser Tab chord when the shell owns it", async () => {
    declaresShell();
    Object.assign(window, {
      omnigentDesktop: {
        kind: "electron",
        onDesktopCommand: () => () => {},
        setDesktopCommandState: () => {},
      },
    });
    renderWorkspace({ showBrowserTab: true });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    const browser = await screen.findByRole("menuitem", { name: "Browser" });
    expect(Array.from(browser.querySelectorAll("kbd"), (key) => key.textContent)).toEqual([
      "Ctrl",
      "T",
    ]);
    resetDesktopCommandsForTests();
  });

  it("ignores number shortcuts from the portalled menu", async () => {
    const { onRightRailTabChange } = renderWorkspace({
      showBrowserTab: true,
      openFiles: ["src/App.tsx"],
      selectedFilePath: "src/App.tsx",
    });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    const browser = await screen.findByRole("menuitem", { name: "Browser" });
    browser.focus();
    fireEvent.keyDown(browser, { key: "1", code: "Digit1" });

    expect(onRightRailTabChange).not.toHaveBeenCalled();
    expect(screen.getByTestId("file-viewer-stub")).toHaveTextContent("src/App.tsx");
  });

  it("renders exactly one '+' — after the nav tabs with no open tabs, trailing the tabs otherwise", () => {
    // No open tabs → "+" follows the nav tabs, outside the right-pinned group.
    declaresShell();
    renderWorkspace({ openFiles: [] });
    expect(screen.getAllByRole("button", { name: "Open new" })).toHaveLength(1);
    const leadingPlus = screen.getByRole("button", { name: "Open new" });
    expect(leadingPlus.closest(".ml-auto")).toBeNull();
    expect(
      screen.getByRole("tablist").compareDocumentPosition(leadingPlus) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    cleanup();

    // With open tabs "+" leads the right-pinned group, outside the scrolling
    // tabs region so it stays put when the tabs overflow.
    declaresShell();
    renderWorkspace({ openFiles: ["src/App.tsx"] });
    expect(screen.getAllByRole("button", { name: "Open new" })).toHaveLength(1);
    const plus = screen.getByRole("button", { name: "Open new" });
    const trailing = plus.closest(".ml-auto")!;
    expect(trailing.firstElementChild).toContainElement(plus);
    const tabsRegion = trailing.previousElementSibling as HTMLElement;
    expect(tabsRegion).toContainElement(screen.getByRole("button", { name: "Close App.tsx" }));
    expect(tabsRegion).not.toContainElement(plus);
  });

  it.each([false, true])(
    "excludes the scrolling tabs from window dragging without excluding the whole toolbar (maximized=%s)",
    (maximized) => {
      renderWorkspace({ openFiles: ["src/App.tsx", "docs/README.md"], maximized });
      const toolbar = screen.getByRole("toolbar", { name: "Workspace tabs" });
      const viewport = toolbar.querySelector(".overflow-x-auto");
      expect(viewport).not.toBeNull();
      expect(viewport).toHaveClass("no-drag");
      expect(viewport).toContainElement(screen.getByRole("button", { name: "Close App.tsx" }));
      expect(toolbar).not.toHaveClass("no-drag");
    },
  );

  it("offers Shell (gated on declared terminals), creating one and opening it as a tab", async () => {
    // Agent declares a shell; creating it resolves to a terminal whose tab key
    // is handed to openTerminalTab.
    declaresShell();
    const created = { id: "terminal_zsh_s1", name: "zsh", session: "u-1", running: true };
    const launch = vi.fn((_name: string, opts?: { onOpen?: (info: unknown) => void }) =>
      opts?.onOpen?.(created),
    );
    useCreateTerminalMock.mockReturnValue({
      launch,
      isPending: false,
      isError: false,
    } as unknown as ReturnType<typeof useCreateTerminal>);

    const { openTerminalTab } = renderWorkspace({ showBrowserTab: false });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: /shell/i }));

    // Launches the first declared shell and opens the created terminal's tab.
    expect(launch).toHaveBeenCalledWith("zsh", expect.any(Object));
    expect(openTerminalTab).toHaveBeenCalledWith("terminal:terminal_zsh_s1");

    // The menu closes on its own after the launch.
    await waitFor(() => expect(screen.queryByRole("menuitem", { name: /shell/i })).toBeNull());
  });

  it("names the current default in the Shell item and launches it on click when several are declared", async () => {
    // Multiple declared terminals → the "Shell" item names the default inline
    // ("Shell (zsh)") and clicking it launches that default; the OTHER types
    // live behind a separate "Other shells" chevron.
    useSessionAgentMock.mockReturnValue({
      data: { terminals: ["zsh", "bash", "fish"] },
    } as unknown as ReturnType<typeof useSessionAgent>);
    const created = { id: "terminal_zsh_s1", name: "zsh", session: "u-2", running: true };
    const launch = vi.fn((_name: string, opts?: { onOpen?: (info: unknown) => void }) =>
      opts?.onOpen?.(created),
    );
    useCreateTerminalMock.mockReturnValue({
      launch,
      isPending: false,
      isError: false,
    } as unknown as ReturnType<typeof useCreateTerminal>);

    const { openTerminalTab } = renderWorkspace({ showBrowserTab: false });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    // The default's type is shown inline in the row's label.
    const shellItem = await screen.findByRole("menuitem", { name: /shell \(zsh\)/i });
    fireEvent.click(shellItem);

    // Launches the default (first-declared) shell without a further pick.
    expect(launch).toHaveBeenCalledWith("zsh", expect.any(Object));
    expect(openTerminalTab).toHaveBeenCalledWith("terminal:terminal_zsh_s1");

    // The menu closes on its own after the launch.
    await waitFor(() => expect(screen.queryByRole("menuitem", { name: /shell/i })).toBeNull());

    // Focus is not restored to the "+" trigger on close — that focus return is
    // what re-opened its tooltip for a frame (the visible flash after launch).
    expect(screen.getByRole("button", { name: "Open new" })).not.toHaveFocus();
  });

  it("opens a Side chat tab from the menu with its composer asked to take focus", async () => {
    const previousHarness = useChatStore.getState().sessionHarness;
    useChatStore.setState({ sessionHarness: "openai-agents", sideChatComposers: {} });
    try {
      const { onRightRailTabChange } = renderWorkspace({ rightRailTab: "sidechat" });

      fireEvent.pointerDown(await screen.findByRole("button", { name: "Open new" }), { button: 0 });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Side chat" }));

      const pendingId = screen.getByTestId("side-chat-pane-stub").firstChild?.textContent ?? "";
      expect(pendingId).toMatch(/^pending:/);
      expect(onRightRailTabChange).toHaveBeenCalledWith("sidechat");
      expect(useChatStore.getState().sideChatComposers).toEqual({
        [pendingId]: { text: "", files: [], autoFocus: true },
      });
    } finally {
      useChatStore.setState({ sessionHarness: previousHarness, sideChatComposers: {} });
    }
  });

  it("does not launch on the multi-shell row when the session is offline", async () => {
    // The row is disabled on an offline session. Its click handler is a
    // sub-trigger's onClick (which Radix runs before its own disabled check), so
    // the handler guards on shellDisabled itself — a click must not fire create.
    useSessionAgentMock.mockReturnValue({
      data: { terminals: ["zsh", "bash", "fish"] },
    } as unknown as ReturnType<typeof useSessionAgent>);
    const launch = vi.fn();
    useCreateTerminalMock.mockReturnValue({
      launch,
      isPending: false,
      isError: false,
    } as unknown as ReturnType<typeof useCreateTerminal>);

    renderWorkspace({ liveness: { kind: "local_stranded" } });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    const shellItem = await screen.findByRole("menuitem", { name: /shell \(zsh\)/i });
    expect(shellItem).toHaveTextContent(/offline/i);
    expect(shellItem).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(shellItem);
    expect(launch).not.toHaveBeenCalled();
  });

  it("lists only the OTHER types in the flyout and remembers a pick as the new default (persisted)", async () => {
    window.localStorage.removeItem("omnigent:preferred-shell");
    useSessionAgentMock.mockReturnValue({
      data: { terminals: ["zsh", "bash", "fish"] },
    } as unknown as ReturnType<typeof useSessionAgent>);
    const launch = vi.fn();
    useCreateTerminalMock.mockReturnValue({
      launch,
      isPending: false,
      isError: false,
    } as unknown as ReturnType<typeof useCreateTerminal>);

    renderWorkspace({ showBrowserTab: false });

    // Open the flyout off the "Shell (zsh)" row (ArrowRight reveals the
    // submenu). It lists only the non-default types — zsh is already named in
    // the row itself.
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    const shellItem = await screen.findByRole("menuitem", { name: /shell \(zsh\)/i });
    shellItem.focus();
    fireEvent.keyDown(shellItem, { key: "ArrowRight" });
    expect(await screen.findByText("Other shells")).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /^Other shells$/i })).toBeNull();
    expect(await screen.findByRole("menuitem", { name: /^bash$/i })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /^fish$/i })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /^zsh$/i })).toBeNull();

    // Pick "bash": launches it and persists as the preferred type (app-global).
    fireEvent.click(screen.getByRole("menuitem", { name: /^bash$/i }));
    expect(launch).toHaveBeenCalledWith("bash", expect.any(Object));
    expect(window.localStorage.getItem("omnigent:preferred-shell")).toBe("bash");

    // A fresh menu seeds its default from the persisted pick — the row now reads
    // "Shell (bash)" and launches bash on click.
    cleanup();
    launch.mockClear();
    useSessionAgentMock.mockReturnValue({
      data: { terminals: ["zsh", "bash", "fish"] },
    } as unknown as ReturnType<typeof useSessionAgent>);
    renderWorkspace({ showBrowserTab: false });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: /shell \(bash\)/i }));
    expect(launch).toHaveBeenCalledWith("bash", expect.any(Object));

    window.localStorage.removeItem("omnigent:preferred-shell");
  });

  it("keeps Shell enabled on a wakeable session — the server reconnects on create", async () => {
    // A runner merely asleep (host up) is reconnected transparently by the
    // server on create, so the item stays clickable and launches as normal.
    declaresShell();
    const launch = vi.fn();
    useCreateTerminalMock.mockReturnValue({
      launch,
      isPending: false,
      isError: false,
    } as unknown as ReturnType<typeof useCreateTerminal>);

    renderWorkspace({ liveness: { kind: "runner_asleep" } });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    const shell = await screen.findByRole("menuitem", { name: /shell/i });
    expect(shell).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(shell);
    expect(launch).toHaveBeenCalledWith("zsh", expect.any(Object));
  });

  it("keeps unpinned pages accessible while a shell reconnects", async () => {
    declaresShell();
    writePinnedWorkspaceTabs([]);
    const launch = vi.fn();
    useCreateTerminalMock.mockReturnValue({
      launch,
      isPending: true,
      isError: false,
    } as unknown as ReturnType<typeof useCreateTerminal>);

    const { onRightRailTabChange } = renderWorkspace({ liveness: { kind: "host_asleep" } });

    const plus = screen.getByRole("button", { name: "Open new" });
    expect(plus).toBeEnabled();
    fireEvent.pointerDown(plus, { button: 0 });
    const shell = await screen.findByRole("menuitem", { name: /reconnecting/i });
    expect(shell).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(shell);
    expect(launch).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("menuitem", { name: "Changes" }));
    expect(onRightRailTabChange).toHaveBeenCalledWith("changes");
  });

  it("disables Shell and labels it Offline when the session can't be reconnected from the web", async () => {
    // host_offline / local_stranded need a CLI reconnect — the browser can't
    // wake them, so the item is disabled and marked Offline.
    declaresShell();
    const launch = vi.fn();
    useCreateTerminalMock.mockReturnValue({
      launch,
      isPending: false,
      isError: false,
    } as unknown as ReturnType<typeof useCreateTerminal>);

    renderWorkspace({ liveness: { kind: "local_stranded" } });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    const shell = await screen.findByRole("menuitem", { name: /shell/i });
    expect(shell).toHaveTextContent(/offline/i);
    expect(shell).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(shell);
    expect(launch).not.toHaveBeenCalled();
  });
});

describe("WorkspacePanel maximize", () => {
  it("shows a full-screen toggle pinned to the right and fires onToggleMaximized", () => {
    const { onToggleMaximized } = renderWorkspace();

    const toggle = screen.getByRole("button", { name: "Full screen" });
    expect(toggle).toHaveClass("text-muted-foreground", "hover:text-foreground");
    fireEvent.click(toggle);

    expect(onToggleMaximized).toHaveBeenCalledTimes(1);
  });

  it("swaps to the exit-full-screen affordance and covers the content region when maximized", () => {
    renderWorkspace({ maximized: true });

    // Label + pressed state flip so the icon reads as a minimize/exit control.
    const toggle = screen.getByRole("button", { name: "Exit full screen" });
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    // The rail breaks out of the docked flex sizing to cover the region, but
    // keeps the same flush/bordered styling so only the width changes — the
    // height is unaffected.
    const panel = screen.getByRole("complementary", { name: "Workspace" });
    expect(panel).toHaveClass("md:absolute", "md:inset-0", "md:border-l");
    expect(panel).not.toHaveClass("md:shrink-0", "md:m-2", "md:rounded-lg");
  });

  it("lets Escape in a full-screen file exit full screen rather than close the tab", () => {
    const { onToggleMaximized, onCloseFile, rerender } = renderWorkspace({
      selectedFilePath: "docs/README.md",
      openFiles: ["docs/README.md"],
      maximized: true,
    });
    fireEvent.click(screen.getByRole("button", { name: "Viewer Escape" }));
    expect(onToggleMaximized).toHaveBeenCalledTimes(1);
    expect(onCloseFile).not.toHaveBeenCalled();

    // Outside full screen the viewer gets no exit-full-screen handler.
    rerender({ maximized: false });
    expect(screen.queryByRole("button", { name: "Viewer Escape" })).toBeNull();
  });

  it.each([
    { name: "a file", selectedFilePath: "docs/README.md", keys: ["Esc"] },
    { name: "the Files tab", selectedFilePath: null, keys: [] },
  ])("lists Esc on Exit full screen only for $name", async ({ selectedFilePath, keys }) => {
    renderWorkspace({ selectedFilePath, openFiles: ["docs/README.md"], maximized: true });
    fireEvent.pointerMove(screen.getByRole("button", { name: "Exit full screen" }).parentElement!, {
      pointerType: "mouse",
    });
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Exit full screen");
    expect(
      Array.from(tip.querySelectorAll('[data-slot="kbd"]')).map((key) => key.textContent),
    ).toEqual(keys);
  });
});

describe("WorkspacePanel tab-strip layout (regression)", () => {
  const declaresShell = () =>
    useSessionAgentMock.mockReturnValue({ data: { terminals: ["zsh"] } } as unknown as ReturnType<
      typeof useSessionAgent
    >);

  // The row containing the fixed nav tabs — the tab strip.
  const strip = () => screen.getByRole("tab", { name: /files/i }).closest("div.border-b")!;

  it("keeps exactly one ml-auto in the strip with no open tabs (trailing group pins right)", () => {
    // Two ml-auto siblings split the free space and strand the nav group
    // mid-strip. The single ml-auto lives on the trailing control group; the
    // nav group must NOT also carry one.
    renderWorkspace({ openFiles: [], showBrowserTab: true });

    expect(strip().querySelectorAll(".ml-auto")).toHaveLength(1);
    const picker = screen.getByRole("button", { name: "Select panel" });
    expect(picker.closest(".ml-auto")).not.toBeNull();
    // The nav tablist stays left — no ml-auto.
    expect(screen.getByRole("tablist")).not.toHaveClass("ml-auto");
  });

  it("keeps exactly one ml-auto in the strip with open tabs (trailing group pins right)", () => {
    // The nav tabs stay anchored on the LEFT with open tabs — the open-tabs
    // region renders to their right and the trailing control group keeps the
    // row's single ml-auto. Two ml-auto siblings would split the free space.
    renderWorkspace({ openFiles: ["src/App.tsx"], showBrowserTab: true });

    expect(strip().querySelectorAll(".ml-auto")).toHaveLength(1);
    // The nav tablist stays left — no ml-auto of its own.
    expect(screen.getByRole("tablist")).not.toHaveClass("ml-auto");
    // The trailing control group owns the single ml-auto, pinning it right.
    expect(screen.getByRole("button", { name: "Select panel" }).closest(".ml-auto")).not.toBeNull();
    // The divider is present (separating the nav tabs from the open tabs) and
    // stays container-query gated to the ≥500px anchored case.
    const divider = strip().querySelector(".bg-border-strong");
    expect(divider).not.toBeNull();
    expect(divider).not.toHaveClass("ml-auto");
  });

  it("renders only populated tab strips in the scroll viewport", () => {
    // FileTabsStrip / TerminalTabsStrip must return null when empty — an empty
    // wrapper would still occupy a slot in the scroller's gap and offset the
    // trailing "+". With a file open (and no shells) the scroller should hold
    // exactly one child: the file-tabs strip (the empty terminal strip is null).
    declaresShell();
    renderWorkspace({ openFiles: ["src/App.tsx"] });

    const plus = screen.getByRole("button", { name: "Open new" });
    // Scroller precedes the trailing group holding "+"; it holds only the tabs.
    const tabsRegion = plus.closest(".ml-auto")!.previousElementSibling as HTMLElement;
    expect(tabsRegion.children).toHaveLength(1);
    expect(tabsRegion).toContainElement(screen.getByRole("button", { name: "Close App.tsx" }));
  });

  it("gives the full-screen button no left padding", () => {
    // The maximize button must not carry a pl-* gap — it sits flush against the
    // preceding nav icon like the rest of the strip.
    renderWorkspace({ openFiles: [] });
    const fullScreen = screen.getByRole("button", { name: "Full screen" });
    expect(fullScreen.parentElement).not.toHaveClass("pl-0.5");
  });
});

describe("WorkspacePanel browser tab", () => {
  it("closes the selected browser with its close button", async () => {
    const title = "Documentation: a complete guide to configuring your workspace and browser";
    const firstView = browserViewId("conv_ws", "docs");
    const browserClose = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, {
      omnigentDesktop: {
        browserClose,
        browserHasView: vi.fn(async (viewId: string) => ({
          exists: true,
          url:
            viewId === firstView ? "https://docs.example.com/guide" : "https://status.example.com/",
          title: viewId === firstView ? title : "",
        })),
      },
    });
    writeSessionWorkspaceState("conv_ws", {
      openBrowsers: ["docs", "status"],
      selectedBrowserId: "docs",
    });
    renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });
    const tab = await screen.findByRole("tab", { name: title });
    expect(tab).toHaveAttribute("title", title);
    expect(tab).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: "status.example.com" })).toBeInTheDocument();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: title }));
    await waitFor(() => expect(screen.queryByRole("menu")).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: `Close ${title}` }));
    await waitFor(() => expect(screen.queryByRole("tab", { name: title })).not.toBeInTheDocument());
    expect(browserClose).toHaveBeenCalledWith(firstView);
    expect(screen.getByRole("tab", { name: "status.example.com" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("leaves Ctrl+Alt+B alone, since ⌘T opens a browser tab", () => {
    const { onRightRailTabChange } = renderWorkspace({ showBrowserTab: true });

    fireEvent.keyDown(window, { code: "KeyB", ctrlKey: true, altKey: true });

    expect(screen.queryByRole("tab", { name: "Browser 1" })).toBeNull();
    expect(onRightRailTabChange).not.toHaveBeenCalledWith("browser");
  });

  it("offers browsers without shell access and creates multiple closable tabs", async () => {
    renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });
    const openBrowser = async () => {
      fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Browser" }));
    };
    await openBrowser();
    const firstView = screen.getByTestId("browser-pane-stub").textContent;
    await openBrowser();
    expect(screen.getAllByRole("tab", { name: /^Browser \d/ })).toHaveLength(2);
    expect(screen.getByTestId("browser-pane-stub").textContent).not.toBe(firstView);
    fireEvent.click(screen.getByRole("tab", { name: "Browser 1" }));
    expect(screen.getByTestId("browser-pane-stub")).toHaveTextContent(firstView!);
    fireEvent.click(screen.getByRole("button", { name: "Close Browser 1" }));
    await waitFor(() =>
      expect(screen.getAllByRole("tab", { name: /^Browser \d/ })).toHaveLength(1),
    );
    fireEvent.click(screen.getByRole("button", { name: "Close Browser 1" }));
    await waitFor(() => expect(screen.queryByTestId("browser-pane-stub")).not.toBeInTheDocument());
    expect(screen.getByTestId("files-panel-stub")).toBeInTheDocument();
  });

  it("offers Browser only from the new-tab menu, without a permanent tab", async () => {
    renderWorkspace({ showBrowserTab: true });
    expect(screen.queryByRole("tab", { name: /^Browser$/i })).toBeNull();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    expect(await screen.findByRole("menuitem", { name: "Browser" })).toBeInTheDocument();
  });

  it("omits Browser entirely when showBrowserTab is false", () => {
    renderWorkspace({ showBrowserTab: false });
    expect(screen.queryByRole("tab", { name: /browser/i })).toBeNull();
    expect(screen.queryByRole("button", { name: "Open new" })).toBeNull();
  });

  it("mounts the browser pane when a browser soft tab is selected", () => {
    writeSessionWorkspaceState("conv_ws", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });
    // The content slot swaps to the embedded browser pane (stubbed here).
    expect(screen.getByTestId("browser-pane-stub")).toBeInTheDocument();
    // And the file scope views are not mounted in that branch.
    expect(screen.queryByTestId("files-panel-stub")).toBeNull();
  });

  it("deactivates the browser pane while the persistent rail is closed", () => {
    writeSessionWorkspaceState("conv_ws", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    renderWorkspace({ showBrowserTab: true, rightRailTab: "browser", open: false, inert: true });

    expect(screen.getByTestId("browser-pane-stub")).toHaveAttribute("data-active", "false");
  });

  it("shows an error when a native browser close fails", async () => {
    renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Browser" }));

    Object.assign(window, {
      omnigentDesktop: { browserClose: vi.fn().mockRejectedValue(new Error("disconnected")) },
    });
    fireEvent.click(screen.getByRole("button", { name: "Close Browser 1" }));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("Couldn't close browser tab. Try again."),
    );
  });
});

describe("WorkspacePanel bulk close with browser tabs", () => {
  it("closes browser tabs with Close other tabs and shows the kept file", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { openFileViewer } = renderWorkspace({ showBrowserTab: true, openFiles: ["README.md"] });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Browser" }));
    expect(screen.getByRole("tab", { name: "Browser 1" })).toBeInTheDocument();

    const browserClose = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, { omnigentDesktop: { browserClose } });
    fireEvent.contextMenu(screen.getByTitle("README.md"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
    await waitFor(() => expect(screen.queryByRole("tab", { name: "Browser 1" })).toBeNull());
    expect(browserClose).toHaveBeenCalledOnce();
    await waitFor(() => expect(openFileViewer).toHaveBeenCalledWith("README.md"));
  });

  it("keeps the rail and the browser tab when its close fails during Close all tabs", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { rerender, onCloseFile, onHide } = renderWorkspace({
      showBrowserTab: true,
      openFiles: ["README.md"],
    });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Browser" }));

    Object.assign(window, {
      omnigentDesktop: { browserClose: vi.fn().mockRejectedValue(new Error("disconnected")) },
    });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close all tabs" }));
    expect(onCloseFile).toHaveBeenCalledWith("README.md");
    rerender({ openFiles: [] });
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("Couldn't close browser tab. Try again."),
    );
    expect(screen.getByRole("tab", { name: "Browser 1" })).toBeInTheDocument();
    expect(onHide).not.toHaveBeenCalled();
  });
});

describe("WorkspacePanel restored side chats", () => {
  it.each([false, true])("automatically adds saved side-chat tabs (mobile: %s)", async (mobile) => {
    isMobileMock.mockReturnValue(mobile);
    const before = useChatStore.getState();
    useChatStore.setState({ sessionHarness: "codex-native" });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(["session", "conv_ws"], {
      id: "conv_ws",
      sideChatAllowed: true,
    });
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValue(
        new Response(
          JSON.stringify({ data: [{ id: "remote-side" }], has_more: true, last_id: "remote-side" }),
        ),
      );
    try {
      const view = renderWorkspace({ queryClient, mobileSideChatsOpen: mobile });
      const container = mobile
        ? screen.getByTestId("side-chats-panel-drawer")
        : screen.getByRole("complementary", { name: "Workspace" });
      const tab = await within(container).findByRole("tab", { name: "Side chat 1" });
      expect(screen.queryByRole("button", { name: "Browse side chats" })).not.toBeInTheDocument();
      expect(fetch).toHaveBeenCalledWith(
        "/v1/sessions/conv_ws/side_chats?limit=20",
        expect.anything(),
      );
      expect(view.onRightRailTabChange).not.toHaveBeenCalled();
      expect(view.onReveal).not.toHaveBeenCalled();
      fireEvent.click(tab);
      if (!mobile) view.rerender({ rightRailTab: "sidechat" });
      expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("remote-side");
      expect(screen.getByTestId("side-chat-pane-stub")).not.toHaveAttribute("data-read-only");
      expect(fetch.mock.calls.filter(([url]) => String(url).includes("/side_chats"))).toHaveLength(
        1,
      );
    } finally {
      useChatStore.setState({ sessionHarness: before.sessionHarness });
    }
  });

  it.each([404, 500])("keeps local tabs when discovery returns %s", async (status) => {
    const before = useChatStore.getState();
    useChatStore.setState({ sessionHarness: "codex-native" });
    writeSessionWorkspaceState("conv_ws", {
      openSideChats: ["local-side"],
      selectedSideChatId: "local-side",
    });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(["session", "conv_ws"], { id: "conv_ws", sideChatAllowed: true });
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(new Response("{}", { status }));
    try {
      renderWorkspace({ queryClient, rightRailTab: "sidechat" });
      await waitFor(() =>
        expect(
          queryClient.isFetching({ queryKey: ["conversation", "conv_ws", "side_chats"] }),
        ).toBe(0),
      );
      expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("local-side");
      expect(readSessionWorkspaceState("conv_ws").openSideChats).toEqual(["local-side"]);
    } finally {
      useChatStore.setState({ sessionHarness: before.sessionHarness });
    }
  });

  it("restores the selected Codex child without overriding the pane's permissions", () => {
    const before = useChatStore.getState();
    useChatStore.setState({ sessionHarness: "codex-native" });
    try {
      // Restored from storage, e.g. on another device or after a reload.
      writeSessionWorkspaceState("conv_ws", {
        openSideChats: ["conv_codex_side"],
        selectedSideChatId: "conv_codex_side",
      });
      renderWorkspace({ rightRailTab: "sidechat" });

      expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_codex_side");
      expect(screen.getByTestId("side-chat-pane-stub")).not.toHaveAttribute("data-read-only");
    } finally {
      useChatStore.setState({ sessionHarness: before.sessionHarness });
    }
  });
});

describe("WorkspacePanel side chat start", () => {
  it("points a pending tab at the server-forked child and seeds its question", async () => {
    const previousHarness = useChatStore.getState().sessionHarness;
    useChatStore.setState({
      sessionHarness: "openai-agents",
      sideChatComposers: { "pending:one": { text: "question", files: [] } },
      sideChatDrafts: {},
    });
    const create = vi
      .spyOn(sessionsApi, "createSideChat")
      .mockResolvedValueOnce({ childSessionId: "conv_fork" } as Awaited<
        ReturnType<typeof sessionsApi.createSideChat>
      >);
    try {
      writeSessionWorkspaceState("conv_ws", {
        openSideChats: ["pending:one"],
        selectedSideChatId: "pending:one",
      });
      renderWorkspace({ rightRailTab: "sidechat" });

      fireEvent.click(screen.getByRole("button", { name: "Start side chat" }));

      await waitFor(() =>
        expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_fork"),
      );
      expect(create).toHaveBeenCalledWith("conv_ws", undefined);
      expect(useChatStore.getState().sideChatComposers["pending:one"]).toBeUndefined();
      expect(useChatStore.getState().sideChatDrafts.conv_fork).toBe("question");
      expect(readSessionWorkspaceState("conv_ws")).toMatchObject({
        openSideChats: ["conv_fork"],
        selectedSideChatId: "conv_fork",
      });
    } finally {
      create.mockRestore();
      useChatStore.setState({
        sessionHarness: previousHarness,
        sideChatComposers: {},
        sideChatDrafts: {},
      });
    }
  });
});

describe("WorkspacePanel mobile side chats", () => {
  const openTabs = () =>
    writeSessionWorkspaceState("conv_ws", {
      openSideChats: ["conv_side_a", "conv_side_b"],
      selectedSideChatId: "conv_side_b",
    });

  it.each(["desktop button", "mobile button"])(
    "keeps a side chat, draft, and queue when close fails (%s)",
    async (entry) => {
      const mobile = entry === "mobile button";
      isMobileMock.mockReturnValue(mobile);
      openTabs();
      const followUp = {
        queueId: "q_side",
        text: "Queued follow-up",
        conversationId: "conv_side_b",
      };
      const otherChat = { queueId: "q_other", text: "Other chat", conversationId: "conv_side_a" };
      const sideQueue = () =>
        useChatStore.getState().queuedMessages.filter((m) => m.conversationId === "conv_side_b");
      const queuedAtStop: unknown[] = [];
      const stop = vi.spyOn(sessionsApi, "stopSession").mockImplementationOnce(async () => {
        queuedAtStop.push(sideQueue());
        throw new Error("offline");
      });
      useChatStore.setState({
        sideChatDrafts: { conv_side_b: "Keep this question" },
        queuedMessages: [followUp, otherChat],
      });
      renderWorkspace({ rightRailTab: "sidechat", mobileSideChatsOpen: true });
      const surface = mobile
        ? screen.getByTestId("side-chats-panel-drawer")
        : screen.getByRole("complementary", { name: "Workspace" });
      const close = () => {
        fireEvent.click(within(surface).getByRole("button", { name: "Close Side chat 2" }));
      };
      close();

      await waitFor(() =>
        expect(toast.error).toHaveBeenCalledWith("Couldn't close side chat. Try again."),
      );
      expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_side_b");
      expect(useChatStore.getState().sideChatDrafts.conv_side_b).toBe("Keep this question");
      expect(sideQueue()).toEqual([followUp]);

      const queuedDuringStop = { ...followUp, queueId: "q_late", text: "Queued while closing" };
      stop.mockImplementationOnce(async () => {
        queuedAtStop.push(sideQueue());
        useChatStore.setState((s) => ({ queuedMessages: [...s.queuedMessages, queuedDuringStop] }));
        return { queued: false };
      });
      close();
      await waitFor(() =>
        expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_side_a"),
      );
      expect(stop.mock.calls).toEqual([["conv_side_b"], ["conv_side_b"]]);
      expect(queuedAtStop).toEqual([[], []]);
      expect(useChatStore.getState().sideChatDrafts.conv_side_b).toBeUndefined();
      expect(useChatStore.getState().queuedMessages).toEqual([otherChat]);
      useChatStore.setState({ queuedMessages: [] });
      stop.mockRestore();
    },
  );

  // Owner level either way: an admin has it without owning the session.
  it.each([
    [true, true],
    [false, false],
  ])("offers a new side chat when the server allows it (%s)", (sideChatAllowed, offered) => {
    isMobileMock.mockReturnValue(true);
    const before = useChatStore.getState();
    useChatStore.setState({ sessionHarness: "claude-native" });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(["session", "conv_ws"], {
      id: "conv_ws",
      agentId: "agent",
      status: "idle",
      createdAt: 0,
      labels: {},
      permissionLevel: 4,
      sideChatAllowed,
    });
    try {
      renderWorkspace({
        rightRailTab: "sidechat",
        mobileSideChatsOpen: true,
        permissionLevel: 4,
        queryClient,
      });

      const drawer = screen.getByTestId("side-chats-panel-drawer");
      expect(within(drawer).queryByRole("button", { name: "New side chat" }) !== null).toBe(
        offered,
      );
    } finally {
      useChatStore.setState({ sessionHarness: before.sessionHarness });
    }
  });

  it("shows the selected side chat in the drawer, not the hidden rail", () => {
    isMobileMock.mockReturnValue(true);
    openTabs();
    const { onMobileSideChatsOpenChange } = renderWorkspace({
      rightRailTab: "sidechat",
      mobileSideChatsOpen: true,
    });

    const drawer = screen.getByTestId("side-chats-panel-drawer");
    expect(drawer).toHaveAttribute("data-state", "open");
    expect(screen.getAllByTestId("side-chat-pane-stub").map((el) => el.textContent)).toEqual([
      "conv_side_b",
    ]);
    expect(drawer).toContainElement(screen.getByTestId("side-chat-pane-stub"));

    fireEvent.click(within(drawer).getByRole("tab", { name: "Side chat 1" }));
    expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_side_a");
    fireEvent.click(within(drawer).getByRole("button", { name: "Close" }));
    expect(onMobileSideChatsOpenChange).toHaveBeenCalledWith(false);
  });

  it("renders the drawer inside the app subtree, beside the hidden rail", () => {
    // The embed scopes its stylesheet to its own root, and native shells scope
    // safe-area insets to the app shell, so a drawer portaled to the body
    // would render unstyled there.
    isMobileMock.mockReturnValue(true);
    openTabs();
    const { view } = renderWorkspace({ rightRailTab: "sidechat", mobileSideChatsOpen: true });

    const drawer = screen.getByTestId("side-chats-panel-drawer");
    expect(view.container).toContainElement(drawer);
    expect(
      screen.getByRole("complementary", { name: "Workspace", hidden: true }),
    ).not.toContainElement(drawer);
  });

  it("keeps the side chat mounted while the drawer is closed", () => {
    // Dismissing the drawer must not unmount the pane: a seeded `/side`
    // question still waiting on the child's agent binding has to go out, and
    // unsent composer text has to survive — as behind a collapsed desktop rail.
    isMobileMock.mockReturnValue(true);
    openTabs();
    renderWorkspace({ rightRailTab: "sidechat", mobileSideChatsOpen: false });

    const drawer = screen.getByTestId("side-chats-panel-drawer");
    expect(drawer).toHaveAttribute("data-state", "closed");
    expect(within(drawer).getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_side_b");
  });

  it("keeps the side chat in the rail on desktop", () => {
    openTabs();
    renderWorkspace({ rightRailTab: "sidechat", mobileSideChatsOpen: true });

    expect(screen.queryByTestId("side-chats-panel-drawer")).toBeNull();
    expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_side_b");
  });
});

describe("WorkspacePanel sub-agent tabs", () => {
  const SUBAGENT_TAB = subagentTabId("conv_child");

  function clientWithSubagent(title = "Research agent", labels: Record<string, string> = {}) {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(["session", "conv_child"], {
      id: "conv_child",
      parentSessionId: "conv_ws",
      title,
      labels,
    } as unknown as Session);
    return queryClient;
  }

  it("bulk closes stop side chats, only hide sub-agent tabs, and ask once about unsaved edits", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    writeSessionWorkspaceState("conv_ws", {
      openSubagentTabs: [SUBAGENT_TAB],
      openSideChats: ["conv_side"],
    });
    const stop = vi.spyOn(sessionsApi, "stopSession").mockResolvedValue(undefined as never);
    let allowLeave = false;
    const fileGuard = vi.fn<FileNavigationGuard>((_path, _options, commit) => {
      if (allowLeave) commit();
    });
    const { onCloseFile, onClosePanel } = renderWorkspace({
      queryClient: clientWithSubagent(),
      selectedFilePath: "README.md",
      openFiles: ["README.md", "notes.md"],
      openPanels: ["changes"],
      fileGuard,
    });
    const rail = screen.getByRole("complementary", { name: "Workspace" });
    const closeAll = async () => {
      fireEvent.pointerDown(within(rail).getByRole("button", { name: "Select panel" }), {
        button: 0,
      });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Close all tabs" }));
    };

    // Declining the unsaved-edits prompt closes and stops nothing, of any kind.
    await closeAll();
    expect(fileGuard).toHaveBeenCalledOnce();
    expect(stop).not.toHaveBeenCalled();
    expect(onCloseFile).not.toHaveBeenCalled();
    expect(onClosePanel).not.toHaveBeenCalled();
    expect(within(rail).getByRole("tab", { name: "Research agent" })).toBeInTheDocument();

    allowLeave = true;
    await closeAll();
    // One prompt for the whole batch.
    expect(fileGuard).toHaveBeenCalledTimes(2);
    expect(onCloseFile.mock.calls).toEqual([["README.md"], ["notes.md"]]);
    expect(onClosePanel).toHaveBeenCalledWith("changes");
    // The side chat's session stops; the sub-agent keeps running, only its tab goes.
    await waitFor(() => expect(stop).toHaveBeenCalledWith("conv_side"));
    expect(stop).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(within(rail).queryByRole("tab", { name: "Research agent" })).toBeNull(),
    );
    expect(within(rail).queryByRole("tab", { name: /^Side chat/ })).toBeNull();
  });

  it("opens a requested sub-agent as a labeled tab without duplicating it", () => {
    const { onRightRailTabChange } = renderWorkspace({ queryClient: clientWithSubagent() });
    const rail = screen.getByRole("complementary", { name: "Workspace" });

    for (let attempt = 0; attempt < 2; attempt++) {
      act(() => {
        useChatStore.setState({ sideChatToOpen: { childId: SUBAGENT_TAB, parentId: "conv_ws" } });
      });
      expect(useChatStore.getState().sideChatToOpen).toBeNull();
    }

    expect(within(rail).getAllByRole("tab", { name: "Research agent" })).toHaveLength(1);
    expect(onRightRailTabChange).toHaveBeenCalledWith("sidechat");
  });

  it("shows the sub-agent's whole session with a full-screen link", () => {
    writeSessionWorkspaceState("conv_ws", { openSubagentTabs: [SUBAGENT_TAB] });
    writeSessionWorkspaceState("conv_ws", {
      openSideChats: ["conv_side"],
      selectedSideChatId: SUBAGENT_TAB,
    });
    renderWorkspace({
      rightRailTab: "sidechat",
      queryClient: clientWithSubagent(),
      initialPath: "/c/conv_ws?debug=1&file=notes.md",
    });
    const rail = screen.getByRole("complementary", { name: "Workspace" });

    // Side chats keep their own numbering beside sub-agent tabs.
    expect(within(rail).getByRole("tab", { name: "Side chat 1" })).toBeInTheDocument();
    const pane = screen.getByTestId("subagent-tab-pane");
    expect(pane).toHaveTextContent("Research agent");
    expect(within(pane).getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_child");
    expect(within(pane).getByTestId("side-chat-pane-stub")).toHaveAttribute(
      "data-read-only",
      "false",
    );
    expect(within(pane).getByTestId("side-chat-pane-stub")).toHaveAttribute(
      "data-full-session",
      "true",
    );
    // Global params like debug carry over, the parent's file param does not, and it opens on Agents.
    expect(within(pane).getByRole("link", { name: "Open full screen" })).toHaveAttribute(
      "href",
      "/c/conv_child?debug=1&panel=agents",
    );
  });

  it("leaves a pending native side chat waiting for its own fork", async () => {
    const before = useChatStore.getState();
    const send = vi.fn(() => Promise.resolve());
    useChatStore.setState({ sessionHarness: "codex-native", boundAgentId: "agent_x", send });
    try {
      writeSessionWorkspaceState("conv_ws", {
        openSideChats: ["pending:one"],
        selectedSideChatId: "pending:one",
      });
      renderWorkspace({ rightRailTab: "sidechat", queryClient: clientWithSubagent() });
      const rail = screen.getByRole("complementary", { name: "Workspace" });
      fireEvent.click(screen.getByRole("button", { name: "Start side chat" }));
      await waitFor(() => expect(send).toHaveBeenCalled());

      act(() => {
        useChatStore.setState({ sideChatToOpen: { childId: SUBAGENT_TAB, parentId: "conv_ws" } });
      });
      expect(within(rail).getByRole("tab", { name: "Research agent" })).toBeInTheDocument();
      expect(within(rail).getByRole("tab", { name: "Side chat 1" })).toBeInTheDocument();

      // The fork that arrives next still replaces the pending tab, not the sub-agent's.
      act(() => {
        useChatStore.setState({ sideChatToOpen: { childId: "conv_fork", parentId: "conv_ws" } });
      });
      expect(within(rail).getByRole("tab", { name: "Research agent" })).toBeInTheDocument();
      fireEvent.click(within(rail).getByRole("tab", { name: "Side chat 1" }));
      expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_fork");
    } finally {
      useChatStore.setState({
        sessionHarness: before.sessionHarness,
        boundAgentId: before.boundAgentId,
        send: before.send,
      });
    }
  });

  it("shows the transcript read-only without edit access", () => {
    canEditMock.mockReturnValue(false);
    writeSessionWorkspaceState("conv_ws", { openSubagentTabs: [SUBAGENT_TAB] });
    writeSessionWorkspaceState("conv_ws", {
      selectedSideChatId: SUBAGENT_TAB,
    });
    renderWorkspace({ rightRailTab: "sidechat", queryClient: clientWithSubagent() });

    expect(screen.getByTestId("side-chat-pane-stub")).toHaveAttribute("data-read-only", "true");
  });

  it.each([
    [
      "a Claude Code sub-agent",
      { "omnigent.wrapper": "claude-code-native-ui-subagent" },
      "Claude Code sub-agents are read-only",
    ],
    ["a closed sub-agent", { "omnigent.closed": "true" }, "This sub-agent session is closed"],
  ])("keeps %s read-only, as its full-screen chat is", (_name, labels, reason) => {
    writeSessionWorkspaceState("conv_ws", {
      openSubagentTabs: [SUBAGENT_TAB],
      selectedSideChatId: SUBAGENT_TAB,
    });
    renderWorkspace({
      rightRailTab: "sidechat",
      queryClient: clientWithSubagent("Explore", labels),
    });

    expect(screen.getByTestId("side-chat-pane-stub")).toHaveAttribute("data-read-only", "true");
    expect(screen.getByTestId("subagent-tab-read-only")).toHaveTextContent(reason);
  });

  it("allows a closed Codex side chat to resume in a sub-agent tab", () => {
    writeSessionWorkspaceState("conv_ws", {
      openSubagentTabs: [SUBAGENT_TAB],
      selectedSideChatId: SUBAGENT_TAB,
    });
    renderWorkspace({
      rightRailTab: "sidechat",
      queryClient: clientWithSubagent("Side chat", {
        "omnigent.closed": "true",
        "omnigent.wrapper": "codex-native-ui-subagent",
        "omnigent.codex_native.agent_nickname": "Side chat",
        "omnigent.codex_native.side_chat_resume": "true",
      }),
    });

    expect(screen.getByTestId("side-chat-pane-stub")).toHaveAttribute("data-read-only", "false");
    expect(screen.queryByTestId("subagent-tab-read-only")).toBeNull();
  });

  it("selects a session's open side-chat tab instead of adding a sub-agent tab for it", () => {
    writeSessionWorkspaceState("conv_ws", {
      openSideChats: ["conv_child"],
      selectedSideChatId: null,
    });
    const { onRightRailTabChange } = renderWorkspace({ queryClient: clientWithSubagent() });

    act(() => {
      useChatStore.setState({ sideChatToOpen: { childId: SUBAGENT_TAB, parentId: "conv_ws" } });
    });

    expect(onRightRailTabChange).toHaveBeenCalledWith("sidechat");
    expect(readSessionWorkspaceState("conv_ws")).toEqual({
      openSideChats: ["conv_child"],
      selectedSideChatId: "conv_child",
    });
  });

  it("closes the tab without stopping the sub-agent", () => {
    const stop = vi.spyOn(sessionsApi, "stopSession");
    writeSessionWorkspaceState("conv_ws", { openSubagentTabs: [SUBAGENT_TAB] });
    writeSessionWorkspaceState("conv_ws", {
      selectedSideChatId: SUBAGENT_TAB,
    });
    renderWorkspace({ rightRailTab: "sidechat", queryClient: clientWithSubagent() });

    fireEvent.click(screen.getByRole("button", { name: "Close Research agent" }));

    expect(screen.queryByRole("tab", { name: "Research agent" })).toBeNull();
    expect(screen.queryByTestId("subagent-tab-pane")).toBeNull();
    expect(stop).not.toHaveBeenCalled();
  });

  it("shows a generic label and no composer until the sub-agent's snapshot loads", () => {
    vi.spyOn(sessionsApi, "getSessionSlim").mockReturnValue(new Promise(() => {}));
    writeSessionWorkspaceState("conv_ws", { openSubagentTabs: [SUBAGENT_TAB] });
    writeSessionWorkspaceState("conv_ws", { selectedSideChatId: SUBAGENT_TAB });
    renderWorkspace({ rightRailTab: "sidechat" });

    expect(screen.getByRole("tab", { name: "Sub-agent" })).toBeInTheDocument();
    expect(screen.getByTestId("side-chat-pane-stub")).toHaveAttribute("data-read-only", "true");
  });

  it("lists the sub-agent in the panel picker and the phone drawer", () => {
    writeSessionWorkspaceState("conv_ws", { openSubagentTabs: [SUBAGENT_TAB] });
    writeSessionWorkspaceState("conv_ws", {
      selectedSideChatId: SUBAGENT_TAB,
    });
    const { onRightRailTabChange } = renderWorkspace({ queryClient: clientWithSubagent() });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Research agent" }));
    expect(onRightRailTabChange).toHaveBeenCalledWith("sidechat");
    cleanup();

    isMobileMock.mockReturnValue(true);
    renderWorkspace({
      rightRailTab: "sidechat",
      mobileSideChatsOpen: true,
      queryClient: clientWithSubagent(),
    });
    const drawer = screen.getByTestId("side-chats-panel-drawer");
    // Long sub-agent titles truncate instead of widening the drawer's tab row.
    const drawerTab = within(drawer).getByRole("tab", { name: "Research agent" });
    expect(within(drawerTab).getByText("Research agent")).toHaveClass("truncate");
    expect(within(drawer).getByTestId("subagent-tab-pane")).toBeInTheDocument();
  });
});

describe("WorkspacePanel panel picker", () => {
  it("selects a file by full path, distinguishing duplicate basenames", () => {
    const { openFileViewer } = renderWorkspace({
      openFiles: ["src/index.ts", "tests/index.ts"],
      selectedFilePath: "src/index.ts",
    });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    expect(screen.getByRole("menuitem", { name: "src/index.ts" })).toHaveAttribute(
      "aria-current",
      "true",
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "tests/index.ts" }));
    expect(openFileViewer).toHaveBeenCalledWith("tests/index.ts");
  });

  it("lists available permanent panels and switches to them", () => {
    const { onRightRailTabChange } = renderWorkspace({ showGithubTab: true });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    for (const name of ["Changes", "Pull Requests", "Agents"]) {
      expect(screen.getByRole("menuitem", { name })).toBeInTheDocument();
    }
    fireEvent.click(screen.getByRole("menuitem", { name: "Pull Requests" }));
    expect(onRightRailTabChange).toHaveBeenCalledWith("github");
  });

  // A real mouse press also releases; Radix's tooltip ignores focus while it
  // still believes the pointer is down on its trigger.
  function openPickerWithMouse() {
    const trigger = screen.getByRole("button", { name: "Select panel" });
    fireEvent.pointerDown(trigger, { button: 0 });
    fireEvent.pointerUp(trigger, { button: 0 });
    return trigger;
  }

  // Radix hands focus back from a timer queued when the menu unmounts; give it
  // a short, bounded window before asserting that nothing refocused.
  async function settleMenuClose() {
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 50);
    });
  }

  it("keeps the Select panel tooltip closed after a mouse pick", async () => {
    renderWorkspace({ openFiles: ["src/App.tsx", "docs/README.md"] });
    const trigger = openPickerWithMouse();
    const item = await screen.findByRole("menuitem", { name: "docs/README.md" });
    fireEvent.pointerDown(item, { button: 0 });
    fireEvent.click(item);
    await settleMenuClose();
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(trigger).not.toHaveFocus();
    // Hovering the button afterwards still shows its tooltip.
    fireEvent.pointerMove(trigger.parentElement!, { pointerType: "mouse" });
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Select panel");
  });

  it("keeps the tooltip closed when the pick releases a press that began on the trigger", async () => {
    renderWorkspace({ openFiles: ["src/App.tsx"] });
    const trigger = screen.getByRole("button", { name: "Select panel" });
    fireEvent.pointerDown(trigger, { button: 0 });
    const item = await screen.findByRole("menuitem", { name: "src/App.tsx" });
    // Releasing on an item that was never pressed is how Radix selects on drag.
    fireEvent.pointerUp(item, { button: 0 });
    await settleMenuClose();
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(trigger).not.toHaveFocus();
  });

  it("keeps the tooltip closed after a mouse click outside the open picker", async () => {
    renderWorkspace({ openFiles: ["src/App.tsx"] });
    const trigger = openPickerWithMouse();
    await screen.findByRole("menu");
    // The outside-press listener attaches a tick after the menu opens.
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 0);
    });
    fireEvent.pointerDown(document.body, { button: 0 });
    await settleMenuClose();
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(trigger).not.toHaveFocus();
  });

  it("returns focus to the trigger after a keyboard pick, even after a press in the menu", async () => {
    renderWorkspace({ openFiles: ["src/App.tsx"] });
    const trigger = screen.getByRole("button", { name: "Select panel" });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "Enter" });
    const item = await screen.findByRole("menuitem", { name: "src/App.tsx" });
    // A press inside the open menu switches the picker to pointer input; the
    // Enter that follows must switch it back so focus still returns.
    fireEvent.pointerDown(item, { button: 0 });
    fireEvent.keyDown(item, { key: "Enter" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    await waitFor(() => expect(trigger).toHaveFocus());
  });

  it("selects an open terminal", () => {
    const { openTerminalTab } = renderWorkspace({ openTerminals: ["terminal:zsh"] });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "zsh" }));
    expect(openTerminalTab).toHaveBeenCalledWith("terminal:zsh");
  });

  it("selects browser and side-chat tabs", () => {
    writeSessionWorkspaceState("conv_ws", {
      openBrowsers: ["browser-one"],
      openSideChats: ["pending:one"],
    });
    const { onRightRailTabChange } = renderWorkspace({ showBrowserTab: true });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Browser 1" }));
    expect(onRightRailTabChange).toHaveBeenCalledWith("browser");
    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Side chat 1" }));
    expect(onRightRailTabChange).toHaveBeenCalledWith("sidechat");
  });
});

it("keeps a contained workspace inline on narrow viewports and scopes its file browser", () => {
  isMobileMock.mockReturnValue(true);
  renderWorkspace({ contained: true, maximized: true });
  expect(screen.getByRole("complementary", { name: "Workspace" })).toHaveClass(
    "absolute",
    "inset-0",
    "flex",
  );
  expect(screen.getByTestId("files-panel-stub")).toHaveAttribute("data-session", "conv_ws");
});

describe("WorkspacePanel desktop menu commands", () => {
  type CommandListener = (event: { command: string; browserViewId: string | null }) => void;
  let sendCommand: CommandListener = () => {};
  const browserClose = vi.fn();
  const browserHasView = vi.fn();
  const browserOpenOrNavigate = vi.fn();

  beforeEach(() => {
    browserClose.mockResolvedValue({ ok: true });
    browserHasView.mockResolvedValue({ exists: false });
    browserOpenOrNavigate.mockResolvedValue({ ok: true });
    Object.assign(window, {
      omnigentDesktop: {
        kind: "electron",
        onDesktopCommand: (callback: CommandListener) => {
          sendCommand = callback;
          return () => {};
        },
        setDesktopCommandState: () => {},
        browserClose,
        browserHasView,
        browserOpenOrNavigate,
      },
    });
  });

  afterEach(() => {
    resetDesktopCommandsForTests();
  });

  /** Put keyboard focus on the rail's tab strip, as a click inside the rail would. */
  function focusRail() {
    const strip = screen.getByRole("toolbar", { name: "Workspace tabs" });
    strip.focus();
    expect(document.activeElement).toBe(strip);
  }

  const close = (focusedViewId: string | null = null) =>
    sendCommand({ command: "close", browserViewId: focusedViewId });

  it("closes the shell on screen when the rail has focus", () => {
    const { onCloseTerminal } = renderWorkspace({
      openTerminals: ["terminal:zsh"],
      selectedTerminalKey: "terminal:zsh",
    });
    focusRail();
    close();
    expect(onCloseTerminal).toHaveBeenCalledWith("terminal:zsh", expect.any(Object));
  });

  it("leaves a shell open for a viewer, who has no close button either", () => {
    const { onCloseTerminal, onHide } = renderWorkspace({
      openTerminals: ["terminal:zsh"],
      selectedTerminalKey: "terminal:zsh",
      permissionLevel: 1,
    });
    focusRail();
    close();
    expect(onCloseTerminal).not.toHaveBeenCalled();
    expect(onHide).not.toHaveBeenCalled();
  });

  it("closes the open file tab", () => {
    const { onCloseFile } = renderWorkspace({
      openFiles: ["src/a.ts"],
      selectedFilePath: "src/a.ts",
    });
    focusRail();
    close();
    expect(onCloseFile).toHaveBeenCalledWith("src/a.ts");
  });

  it("closes the open file only once its viewer allows dropping unsaved edits", () => {
    const allowClose: (() => void)[] = [];
    const fileGuard = vi.fn<FileNavigationGuard>((_path, _options, commit) => {
      allowClose.push(commit);
    });
    const { onCloseFile } = renderWorkspace({
      openFiles: ["src/a.ts"],
      selectedFilePath: "src/a.ts",
      fileGuard,
    });
    focusRail();
    close();
    expect(fileGuard).toHaveBeenCalledWith(null, undefined, expect.any(Function));
    expect(onCloseFile).not.toHaveBeenCalled();
    act(() => allowClose[0]!());
    expect(onCloseFile).toHaveBeenCalledWith("src/a.ts");
  });

  it("closes the browser tab whose embedded view has focus, with focus outside the rail", async () => {
    writeSessionWorkspaceState("conv_ws", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });

    close(browserViewId("conv_ws", "browser-1"));
    await waitFor(() =>
      expect(browserClose).toHaveBeenCalledWith(browserViewId("conv_ws", "browser-1")),
    );
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "Browser 1" })).not.toBeInTheDocument(),
    );
  });

  it("closes a tab clicked where nothing takes focus, such as a new tab's empty page", async () => {
    writeSessionWorkspaceState("conv_ws", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });

    await userEvent.setup().click(screen.getByTestId("browser-pane-stub"));
    close();
    await waitFor(() =>
      expect(browserClose).toHaveBeenCalledWith(browserViewId("conv_ws", "browser-1")),
    );
  });

  it("keeps focus in the rail after closing a tab, so the next Close closes the next tab", async () => {
    writeSessionWorkspaceState("conv_ws", {
      openBrowsers: ["browser-1", "browser-2"],
      selectedBrowserId: "browser-2",
    });
    renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });

    // Browser 2's page has focus; closing it removes the focused view.
    close(browserViewId("conv_ws", "browser-2"));
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "Browser 2" })).not.toBeInTheDocument(),
    );
    close();
    await waitFor(() =>
      expect(browserClose).toHaveBeenCalledWith(browserViewId("conv_ws", "browser-1")),
    );
  });

  it("closes an unpinned page tab, hiding the rail once it was the last tab", () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { onClosePanel, onHide, rerender } = renderWorkspace({
      rightRailTab: "changes",
      openPanels: ["changes"],
    });
    focusRail();
    close();
    expect(onClosePanel).toHaveBeenCalledWith("changes");
    expect(onHide).not.toHaveBeenCalled();

    rerender({ rightRailTab: "files", openPanels: [] });
    expect(onHide).toHaveBeenCalledTimes(1);
  });

  it("hides the rail on Close from a fixed page", () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { onHide } = renderWorkspace({ rightRailTab: "files" });
    focusRail();
    close();
    expect(onHide).toHaveBeenCalledTimes(1);
  });

  it("passes Close on when focus is outside the rail and its browser view", () => {
    const onClose = vi.fn();
    const { onCloseFile, onHide } = renderWorkspace({
      openFiles: ["src/a.ts"],
      selectedFilePath: "src/a.ts",
    });
    // A lower-priority handler, as AppShell registers, receives what the rail declines.
    renderHook(() => useDesktopCommand("close", onClose));

    close("browser-tab:another-session:tab");
    expect(onCloseFile).not.toHaveBeenCalled();
    expect(onHide).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("ignores Close while the workspace is still starting", () => {
    const { onCloseFile, onHide } = renderWorkspace({
      pending: true,
      openFiles: ["src/a.ts"],
      selectedFilePath: "src/a.ts",
    });
    focusRail();
    close();
    expect(onCloseFile).not.toHaveBeenCalled();
    expect(onHide).not.toHaveBeenCalled();
  });

  it("opens New Browser Tab over an open file only once its viewer allows it", () => {
    const allowLeaving: (() => void)[] = [];
    const fileGuard = vi.fn<FileNavigationGuard>((_path, _options, commit) => {
      allowLeaving.push(commit);
    });
    const { onRightRailTabChange } = renderWorkspace({
      showBrowserTab: true,
      openFiles: ["src/a.ts"],
      selectedFilePath: "src/a.ts",
      fileGuard,
    });
    sendCommand({ command: "new-browser-tab", browserViewId: null });
    expect(fileGuard).toHaveBeenCalledWith(null, undefined, expect.any(Function));
    expect(onRightRailTabChange).not.toHaveBeenCalledWith("browser");
    act(() => allowLeaving[0]!());
    expect(onRightRailTabChange).toHaveBeenCalledWith("browser");
  });

  it("does not close a page that a stale shell selection leaves unselected", () => {
    // Unpinned, Changes is an open page tab that Close could remove.
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { onClosePanel } = renderWorkspace({
      rightRailTab: "changes",
      openPanels: ["changes"],
      selectedTerminalKey: "terminal:gone",
      openTerminals: [],
    });
    focusRail();
    close();
    expect(onClosePanel).not.toHaveBeenCalled();
  });

  describe("a browser tab opened with New Browser Tab", () => {
    const pane = () => screen.getByTestId("browser-pane-stub");
    const viewOf = (tabId: string) => browserViewId("conv_ws", tabId);
    let chatBox: HTMLTextAreaElement;

    beforeEach(() => {
      writeSessionWorkspaceState("conv_ws", {
        openBrowsers: ["browser-1"],
        selectedBrowserId: "browser-1",
      });
      // Stands in for the chat composer, outside the rail.
      chatBox = document.createElement("textarea");
      document.body.append(chatBox);
    });

    afterEach(() => {
      chatBox.remove();
    });

    it.each([
      ["before the menu opens", true],
      ["after the menu opens", false],
    ])(
      "returns focus to the browser page a tab was opened from with the + menu, answered %s",
      async (_when, answerFirst) => {
        let answer: (viewId: string | null) => void = () => {};
        const browserFocusedView = vi.fn(
          () =>
            new Promise<string | null>((resolve) => {
              answer = resolve;
            }),
        );
        Object.assign((window as unknown as { omnigentDesktop: object }).omnigentDesktop, {
          browserFocusedView,
        });
        renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });
        // A click into the page takes keyboard focus out of this window's document.
        await act(async () => {
          window.dispatchEvent(new Event("blur"));
        });
        if (answerFirst) await act(async () => answer(viewOf("browser-1")));
        fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), {
          button: 0,
          ctrlKey: false,
        });
        fireEvent.click(await screen.findByRole("menuitem", { name: "Browser" }));
        if (!answerFirst) await act(async () => answer(viewOf("browser-1")));
        await waitFor(() => expect(pane()).not.toHaveTextContent(viewOf("browser-1")));

        closeNewTab();
        await waitFor(() => expect(pane()).toHaveTextContent(viewOf("browser-1")));
        expect(pane()).toHaveAttribute("data-focus", "page");
      },
    );

    it.each(["rerender", "remount"] as const)(
      "opens nothing when the session changes before the shell answers the + menu (%s)",
      async (switching) => {
        let answer: (viewId: string | null) => void = () => {};
        Object.assign((window as unknown as { omnigentDesktop: object }).omnigentDesktop, {
          browserFocusedView: () =>
            new Promise<string | null>((resolve) => {
              answer = resolve;
            }),
        });
        const { onRightRailTabChange, onReveal, rerender, view } = renderWorkspace({
          showBrowserTab: true,
          rightRailTab: "browser",
        });
        await act(async () => {
          window.dispatchEvent(new Event("blur"));
        });
        fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), {
          button: 0,
          ctrlKey: false,
        });
        fireEvent.click(await screen.findByRole("menuitem", { name: "Browser" }));
        // The shell can unmount the rail on the way (through Home) and keep its handlers.
        if (switching === "rerender") rerender({ conversationId: "conv_next" });
        else view.unmount();
        onRightRailTabChange.mockClear();
        onReveal.mockClear();

        await act(async () => answer(viewOf("browser-1")));

        expect(onRightRailTabChange).not.toHaveBeenCalled();
        expect(onReveal).not.toHaveBeenCalled();
        expect(readSessionWorkspaceState("conv_ws")?.openBrowsers).toEqual(["browser-1"]);
      },
    );

    it("returns focus to the chat box for a tab opened from the + menu", async () => {
      renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });
      chatBox.focus();
      // Radix opens the menu on pointerdown, before it takes focus from the chat box.
      fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Browser" }));
      await waitFor(() => expect(pane()).not.toHaveTextContent(viewOf("browser-1")));

      closeNewTab();
      await waitFor(() => expect(chatBox).toHaveFocus());
      expect(pane()).toHaveTextContent(viewOf("browser-1"));
    });

    async function openNewTab(focusedViewId: string | null = null) {
      sendCommand({ command: "new-browser-tab", browserViewId: focusedViewId });
      await waitFor(() => expect(pane()).not.toHaveTextContent(viewOf("browser-1")));
      expect(pane()).toHaveAttribute("data-focus", "address");
    }

    /** Close the new tab as Close (⌘W) from its address bar would. */
    function closeNewTab() {
      focusRail();
      close();
    }

    it("takes focus in its address bar, and Close puts focus back in the chat box", async () => {
      renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });
      chatBox.focus();
      await openNewTab();

      closeNewTab();
      await waitFor(() => expect(chatBox).toHaveFocus());
      expect(pane()).toHaveTextContent(viewOf("browser-1"));
    });

    it("returns to the browser tab whose page had focus, and focuses that page", async () => {
      renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });
      await openNewTab(viewOf("browser-1"));

      closeNewTab();
      await waitFor(() => expect(pane()).toHaveTextContent(viewOf("browser-1")));
      expect(pane()).toHaveAttribute("data-focus", "page");
    });

    it("returns to the shell it was opened from", async () => {
      const { openTerminalTab, rerender } = renderWorkspace({
        showBrowserTab: true,
        openTerminals: ["terminal:zsh"],
        selectedTerminalKey: "terminal:zsh",
      });
      focusRail();
      sendCommand({ command: "new-browser-tab", browserViewId: null });
      // AppShell answers onRightRailTabChange("browser") by showing the new tab.
      rerender({ selectedTerminalKey: null, rightRailTab: "browser" });
      await screen.findByTestId("browser-pane-stub");

      closeNewTab();
      await waitFor(() =>
        expect(openTerminalTab).toHaveBeenCalledWith("terminal:zsh", { focus: true }),
      );
    });

    it.each(["switching sessions", "an unmount"])(
      "leaves the next session's rail alone when the close finishes after %s",
      async (away) => {
        let finishClose: (result: { ok: boolean }) => void = () => {};
        browserClose.mockReturnValueOnce(
          new Promise((resolve) => {
            finishClose = resolve;
          }),
        );
        const { openTerminalTab, rerender, view } = renderWorkspace({
          showBrowserTab: true,
          openTerminals: ["terminal:zsh"],
          selectedTerminalKey: "terminal:zsh",
        });
        focusRail();
        sendCommand({ command: "new-browser-tab", browserViewId: null });
        rerender({ selectedTerminalKey: null, rightRailTab: "browser" });
        await screen.findByTestId("browser-pane-stub");

        closeNewTab();
        // The shell can unmount the rail on the way (through Home) and keep its handlers.
        if (away === "switching sessions") {
          rerender({ conversationId: "conv_other", openTerminals: [], rightRailTab: "files" });
        } else {
          view.unmount();
        }
        await act(async () => finishClose({ ok: true }));
        expect(openTerminalTab).not.toHaveBeenCalled();
      },
    );

    it("shows that shell again without taking focus from the chat box", async () => {
      const { openTerminalTab, rerender } = renderWorkspace({
        showBrowserTab: true,
        openTerminals: ["terminal:zsh"],
        selectedTerminalKey: "terminal:zsh",
      });
      chatBox.focus();
      sendCommand({ command: "new-browser-tab", browserViewId: null });
      rerender({ selectedTerminalKey: null, rightRailTab: "browser" });
      await screen.findByTestId("browser-pane-stub");

      closeNewTab();
      await waitFor(() =>
        expect(openTerminalTab).toHaveBeenCalledWith("terminal:zsh", { focus: false }),
      );
      expect(chatBox).toHaveFocus();
    });

    it("forgets where it came from once the user switches tabs", async () => {
      renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });
      chatBox.focus();
      await openNewTab();
      fireEvent.click(screen.getByRole("tab", { name: "Browser 1" }));
      fireEvent.click(screen.getByRole("tab", { name: "Browser 2" }));

      closeNewTab();
      await waitFor(() =>
        expect(screen.queryByRole("tab", { name: "Browser 2" })).not.toBeInTheDocument(),
      );
      expect(chatBox).not.toHaveFocus();
    });

    it("doesn't reopen a file closed while the new tab's close is still pending", async () => {
      let finishClose: (result: { ok: boolean }) => void = () => {};
      browserClose.mockReturnValueOnce(
        new Promise((resolve) => {
          finishClose = resolve;
        }),
      );
      const { openFileViewer, onCloseFile, rerender } = renderWorkspace({
        showBrowserTab: true,
        rightRailTab: "browser",
        openFiles: ["src/a.ts"],
        selectedFilePath: "src/a.ts",
      });
      sendCommand({ command: "new-browser-tab", browserViewId: null });
      // The shell shows the new tab in place of the file.
      rerender({ openFiles: ["src/a.ts"], selectedFilePath: null });
      await waitFor(() => expect(pane()).toHaveAttribute("data-focus", "address"));

      closeNewTab();
      fireEvent.click(screen.getByRole("button", { name: "Close a.ts" }));
      expect(onCloseFile).toHaveBeenCalledWith("src/a.ts");
      rerender({ openFiles: [], selectedFilePath: null });
      openFileViewer.mockClear();
      await act(async () => finishClose({ ok: true }));

      expect(openFileViewer).not.toHaveBeenCalled();
    });

    it("stays on a tab the user picks while the close is still pending", async () => {
      writeSessionWorkspaceState("conv_ws", {
        openBrowsers: ["browser-1", "browser-2"],
        selectedBrowserId: "browser-1",
      });
      let finishClose: (result: { ok: boolean }) => void = () => {};
      browserClose.mockReturnValueOnce(
        new Promise((resolve) => {
          finishClose = resolve;
        }),
      );
      renderWorkspace({ showBrowserTab: true, rightRailTab: "browser" });
      chatBox.focus();
      await openNewTab();

      closeNewTab();
      fireEvent.click(screen.getByRole("tab", { name: "Browser 2" }));
      await act(async () => finishClose({ ok: true }));

      expect(screen.queryByRole("tab", { name: "Browser 3" })).not.toBeInTheDocument();
      expect(pane()).toHaveTextContent(viewOf("browser-2"));
      expect(chatBox).not.toHaveFocus();
    });
  });

  it("opens a browser tab for New Browser Tab when the workspace offers browsers", () => {
    const { onRightRailTabChange, onReveal } = renderWorkspace({ showBrowserTab: true });
    sendCommand({ command: "new-browser-tab", browserViewId: null });
    expect(onRightRailTabChange).toHaveBeenCalledWith("browser");
    expect(onReveal).toHaveBeenCalled();
  });

  it("steps through the tabs in strip order, wrapping at either end, and shows the rail", () => {
    writePinnedWorkspaceTabs(["files"]);
    const { openFileViewer, openTerminalTab, onReveal } = renderWorkspace({
      open: false,
      openFiles: ["src/a.ts"],
      openTerminals: ["terminal:zsh"],
    });
    sendCommand({ command: "next-tab", browserViewId: null });
    sendCommand({ command: "previous-tab", browserViewId: null });
    expect(openFileViewer).toHaveBeenCalledWith("src/a.ts");
    expect(openTerminalTab).toHaveBeenCalledWith("terminal:zsh");
    expect(onReveal).toHaveBeenCalledTimes(2);
  });

  it("steps from a file with unsaved edits to another tab only once its viewer allows it", () => {
    const allow: (() => void)[] = [];
    const fileGuard = vi.fn<FileNavigationGuard>((_path, _options, commit) => {
      allow.push(commit);
    });
    const { openTerminalTab, onReveal } = renderWorkspace({
      openFiles: ["src/a.ts"],
      selectedFilePath: "src/a.ts",
      openTerminals: ["terminal:zsh"],
      fileGuard,
    });
    // Keep editing: the file stays on screen.
    sendCommand({ command: "next-tab", browserViewId: null });
    expect(fileGuard).toHaveBeenCalledWith(null, undefined, expect.any(Function));
    expect(openTerminalTab).not.toHaveBeenCalled();
    expect(onReveal).not.toHaveBeenCalled();

    act(() => allow[0]!());
    expect(openTerminalTab).toHaveBeenCalledWith("terminal:zsh");
    expect(onReveal).toHaveBeenCalledTimes(1);
  });

  it("shows a reopened browser tab when a later reopen fails", async () => {
    writeSessionWorkspaceState("conv_two", {
      openBrowsers: ["browser-1", "browser-2"],
      selectedBrowserId: "browser-1",
    });
    browserHasView.mockImplementation(async (viewId: string) => ({
      exists: true,
      url: viewId.endsWith("browser-1") ? "https://one.example/" : "https://two.example/",
    }));
    const { onRightRailTabChange } = renderWorkspace({
      conversationId: "conv_two",
      showBrowserTab: true,
      rightRailTab: "browser",
    });
    const closeTab = async (name: string) => {
      await screen.findByRole("tab", { name });
      fireEvent.click(screen.getByRole("button", { name: `Close ${name}` }));
      await waitFor(() => expect(screen.queryByRole("tab", { name })).not.toBeInTheDocument());
    };
    await closeTab("one.example");
    await closeTab("two.example");
    const settle: ((result: { ok: boolean; error?: string }) => void)[] = [];
    browserOpenOrNavigate.mockImplementation(
      () =>
        new Promise((resolve) => {
          settle.push(resolve);
        }),
    );
    sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    await waitFor(() => expect(settle).toHaveLength(2));
    onRightRailTabChange.mockClear();

    await act(async () => settle[1]!({ ok: false, error: "browser view cap reached" }));
    await act(async () => settle[0]!({ ok: true }));

    expect(onRightRailTabChange).toHaveBeenCalledWith("browser");
    expect(await screen.findByRole("tab", { name: "two.example" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("keeps a browser tab it couldn't reopen in its place, so Reopen Closed Tab can try again", async () => {
    writeSessionWorkspaceState("conv_retry", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    browserHasView.mockResolvedValue({ exists: true, url: "https://example.com/" });
    const { onRightRailTabChange, openFileViewer } = renderWorkspace({
      conversationId: "conv_retry",
      showBrowserTab: true,
      rightRailTab: "browser",
      openFiles: ["src/a.ts"],
    });
    await screen.findByRole("tab", { name: "example.com" });
    fireEvent.click(screen.getByRole("button", { name: "Close example.com" }));
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "example.com" })).not.toBeInTheDocument(),
    );
    const reopen = () => sendCommand({ command: "reopen-closed-tab", browserViewId: null });

    let failReopen: (result: { ok: boolean; error?: string }) => void = () => {};
    browserOpenOrNavigate.mockReturnValueOnce(
      new Promise((resolve) => {
        failReopen = resolve;
      }),
    );
    reopen();
    // A file closed while the page is still loading is the newest closed tab.
    fireEvent.click(screen.getByRole("button", { name: "Close a.ts" }));
    await act(async () => failReopen({ ok: false, error: "browser view cap reached — close one" }));
    expect(toast.error).toHaveBeenCalledWith(
      "Couldn't reopen the browser tab: browser view cap reached — close one",
    );
    expect(screen.queryAllByRole("tab", { name: /^Browser|example\.com/ })).toHaveLength(0);

    reopen();
    expect(openFileViewer).toHaveBeenCalledExactlyOnceWith("src/a.ts");
    reopen();
    await waitFor(() => expect(onRightRailTabChange).toHaveBeenCalledWith("browser"));
    expect(browserOpenOrNavigate).toHaveBeenLastCalledWith(
      expect.stringMatching(/^browser-tab:conv_retry:/),
      "https://example.com/",
      undefined,
      { force: true },
    );
  });

  it.each(["rerender", "remount"] as const)(
    "leaves the next session's rail alone when a reopen finishes after switching (%s)",
    async (switching) => {
      writeSessionWorkspaceState("conv_first", {
        openBrowsers: ["browser-1"],
        selectedBrowserId: "browser-1",
      });
      browserHasView.mockResolvedValue({ exists: true, url: "https://example.com/" });
      const { onRightRailTabChange, rerender, view } = renderWorkspace({
        conversationId: "conv_first",
        showBrowserTab: true,
        rightRailTab: "browser",
      });
      await screen.findByRole("tab", { name: "example.com" });
      fireEvent.click(screen.getByRole("button", { name: "Close example.com" }));
      await waitFor(() =>
        expect(screen.queryByRole("tab", { name: "example.com" })).not.toBeInTheDocument(),
      );
      let finish: (result: { ok: boolean }) => void = () => {};
      browserOpenOrNavigate.mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      );
      sendCommand({ command: "reopen-closed-tab", browserViewId: null });
      // The shell can unmount the rail on the way (through Home) and keep its handlers.
      if (switching === "rerender") rerender({ conversationId: "conv_second" });
      else view.unmount();
      const callsBefore = onRightRailTabChange.mock.calls.length;
      await act(async () => finish({ ok: true }));

      expect(onRightRailTabChange.mock.calls.slice(callsBefore)).not.toContainEqual(["browser"]);
    },
  );

  it("remembers a browser tab's page when it closes before the strip has loaded it", async () => {
    writeSessionWorkspaceState("conv_meta", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    // The strip's lookup never answers; the view still knows its page when the tab closes.
    browserHasView
      .mockImplementationOnce(() => new Promise(() => {}))
      .mockResolvedValue({ exists: true, url: "https://example.com/" });
    renderWorkspace({ conversationId: "conv_meta", showBrowserTab: true, rightRailTab: "browser" });
    await screen.findByRole("tab", { name: "Browser 1" });
    fireEvent.click(screen.getByRole("button", { name: "Close Browser 1" }));
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "Browser 1" })).not.toBeInTheDocument(),
    );

    sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    await waitFor(() =>
      expect(browserOpenOrNavigate).toHaveBeenCalledWith(
        expect.stringMatching(/^browser-tab:conv_meta:/),
        "https://example.com/",
        undefined,
        { force: true },
      ),
    );
  });

  it("records nothing when an agent navigation keeps the agent tab during its close", async () => {
    writeSessionWorkspaceState("conv_agent_kept", {
      openBrowsers: [AGENT_BROWSER_TAB_ID],
      selectedBrowserId: AGENT_BROWSER_TAB_ID,
    });
    let finishLookup: (page: { exists: boolean; url: string }) => void = () => {};
    // The strip's lookup never answers, so the close asks the view for its page.
    browserHasView
      .mockImplementationOnce(() => new Promise(() => {}))
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finishLookup = resolve;
        }),
      );
    const { openFileViewer } = renderWorkspace({
      conversationId: "conv_agent_kept",
      showBrowserTab: true,
      rightRailTab: "browser",
      openFiles: ["src/a.ts"],
    });
    fireEvent.click(screen.getByRole("button", { name: "Close a.ts" }));
    const agentTab = await screen.findByRole("tab", { name: "Browser 1" });
    fireEvent.click(screen.getByRole("button", { name: "Close Browser 1" }));
    await waitFor(() => expect(browserHasView).toHaveBeenCalledTimes(2));
    act(() =>
      emitBrowserActionRequest(
        { type: "browser_action_request", actionId: "navigate-2", action: "navigate", args: {} },
        "conv_agent_kept",
      ),
    );
    await act(async () => finishLookup({ exists: true, url: "https://example.com/" }));

    expect(browserClose).not.toHaveBeenCalled();
    expect(toast.error).not.toHaveBeenCalled();
    expect(agentTab).toBeInTheDocument();
    // Reopen Closed Tab goes to the file; the kept tab was never recorded as closed.
    sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    expect(openFileViewer).toHaveBeenCalledExactlyOnceWith("src/a.ts");
  });

  it("reopens tabs in the order they were closed, even if a browser close finishes last", async () => {
    writeSessionWorkspaceState("conv_order", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    browserHasView.mockResolvedValue({ exists: true, url: "https://example.com/" });
    const { openFileViewer } = renderWorkspace({
      conversationId: "conv_order",
      showBrowserTab: true,
      rightRailTab: "browser",
      openFiles: ["src/a.ts"],
    });
    await screen.findByRole("tab", { name: "example.com" });
    let finishClose: (result: { ok: boolean }) => void = () => {};
    browserClose.mockReturnValueOnce(
      new Promise((resolve) => {
        finishClose = resolve;
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Close example.com" }));
    // The file closes after the browser tab, while the browser close is still pending.
    fireEvent.click(screen.getByRole("button", { name: "Close a.ts" }));
    await act(async () => finishClose({ ok: true }));
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "example.com" })).not.toBeInTheDocument(),
    );

    sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    expect(openFileViewer).toHaveBeenCalledExactlyOnceWith("src/a.ts");
    expect(browserOpenOrNavigate).not.toHaveBeenCalled();
    sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    await waitFor(() => expect(browserOpenOrNavigate).toHaveBeenCalledTimes(1));
  });

  describe("Reopen Closed Tab with an open file's edits", () => {
    function guardedFile() {
      const allow: (() => void)[] = [];
      const fileGuard = vi.fn<FileNavigationGuard>((_path, _options, commit) => {
        allow.push(commit);
      });
      return { allow, fileGuard };
    }
    const reopen = () => sendCommand({ command: "reopen-closed-tab", browserViewId: null });

    it("keeps a closed file in the history while the open file's edits are kept", () => {
      const { allow, fileGuard } = guardedFile();
      const { openFileViewer } = renderWorkspace({
        conversationId: "conv_keep_file",
        openFiles: ["src/a.ts", "src/b.ts"],
        selectedFilePath: "src/b.ts",
        fileGuard,
      });
      fireEvent.click(screen.getByRole("button", { name: "Close a.ts" }));

      reopen();
      expect(fileGuard).toHaveBeenLastCalledWith("src/a.ts", undefined, expect.any(Function));
      expect(openFileViewer).not.toHaveBeenCalled();
      // Keep editing never commits, so the next Reopen Closed Tab asks about a.ts again.
      reopen();
      expect(fileGuard).toHaveBeenCalledTimes(2);
      act(() => allow[1]!());
      expect(openFileViewer).toHaveBeenCalledExactlyOnceWith("src/a.ts");
    });

    it.each([
      ["a blank tab", { exists: false }],
      ["its last page", { exists: true, url: "https://example.com/" }],
    ] as const)(
      "shows a reopened browser tab, %s, only once the open file allows it",
      async (_name, page) => {
        writeSessionWorkspaceState("conv_keep_browser", {
          openBrowsers: ["browser-1"],
          selectedBrowserId: "browser-1",
        });
        browserHasView.mockResolvedValue(page);
        const { allow, fileGuard } = guardedFile();
        const { onRightRailTabChange, rerender } = renderWorkspace({
          conversationId: "conv_keep_browser",
          showBrowserTab: true,
          rightRailTab: "browser",
          fileGuard,
        });
        const tabName = page.exists ? "example.com" : "Browser 1";
        await screen.findByRole("tab", { name: tabName });
        fireEvent.click(screen.getByRole("button", { name: `Close ${tabName}` }));
        await waitFor(() =>
          expect(screen.queryByRole("tab", { name: tabName })).not.toBeInTheDocument(),
        );
        // A file with unsaved edits is on screen now.
        rerender({
          conversationId: "conv_keep_browser",
          showBrowserTab: true,
          rightRailTab: "browser",
          openFiles: ["src/a.ts"],
          selectedFilePath: "src/a.ts",
          fileGuard,
        });
        onRightRailTabChange.mockClear();

        reopen();
        expect(fileGuard).toHaveBeenCalledTimes(1);
        // Keep editing: nothing reopens, and the next Reopen Closed Tab asks again.
        reopen();
        expect(fileGuard).toHaveBeenCalledTimes(2);
        expect(browserOpenOrNavigate).not.toHaveBeenCalled();
        expect(onRightRailTabChange).not.toHaveBeenCalledWith("browser");

        act(() => allow[1]!());
        if (page.exists) {
          // The page reopens once, then the rail asks again before leaving the file.
          await waitFor(() => expect(fileGuard).toHaveBeenCalledTimes(3));
          expect(browserOpenOrNavigate).toHaveBeenCalledTimes(1);
          act(() => allow[2]!());
        }
        expect(onRightRailTabChange).toHaveBeenCalledWith("browser");
      },
    );
  });

  it("records a browser tab closed twice while its close is pending only once", async () => {
    writeSessionWorkspaceState("conv_twice", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    browserHasView.mockResolvedValue({ exists: true, url: "https://example.com/" });
    const { openFileViewer } = renderWorkspace({
      conversationId: "conv_twice",
      showBrowserTab: true,
      rightRailTab: "browser",
      openFiles: ["src/a.ts"],
    });
    await screen.findByRole("tab", { name: "example.com" });
    fireEvent.click(screen.getByRole("button", { name: "Close a.ts" }));
    let finishClose: (result: { ok: boolean }) => void = () => {};
    browserClose.mockReturnValueOnce(
      new Promise((resolve) => {
        finishClose = resolve;
      }),
    );
    const closeBrowser = screen.getByRole("button", { name: "Close example.com" });
    fireEvent.click(closeBrowser);
    fireEvent.click(closeBrowser);
    await act(async () => finishClose({ ok: true }));
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "example.com" })).not.toBeInTheDocument(),
    );

    const reopen = () => sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    reopen();
    await waitFor(() => expect(browserOpenOrNavigate).toHaveBeenCalledTimes(1));
    // The next reopen goes to the file closed before it, not to the same page again.
    reopen();
    expect(openFileViewer).toHaveBeenCalledExactlyOnceWith("src/a.ts");
    expect(browserOpenOrNavigate).toHaveBeenCalledTimes(1);
  });

  it("records a browser tab closed again from a remounted rail only once", async () => {
    writeSessionWorkspaceState("conv_twice_remount", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    browserHasView.mockResolvedValue({ exists: true, url: "https://example.com/" });
    const props = {
      conversationId: "conv_twice_remount",
      showBrowserTab: true,
      rightRailTab: "browser" as const,
      openFiles: ["src/a.ts"],
    };
    const first = renderWorkspace(props);
    await screen.findByRole("tab", { name: "example.com" });
    fireEvent.click(screen.getByRole("button", { name: "Close a.ts" }));
    let finishClose: (result: { ok: boolean }) => void = () => {};
    browserClose.mockReturnValueOnce(
      new Promise((resolve) => {
        finishClose = resolve;
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Close example.com" }));
    await waitFor(() => expect(browserClose).toHaveBeenCalledTimes(1));
    // Leaving and coming back mounts a new rail, which still lists the tab.
    first.view.unmount();
    const { openFileViewer } = renderWorkspace(props);
    fireEvent.click(await screen.findByRole("button", { name: "Close example.com" }));
    await act(async () => finishClose({ ok: true }));
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "example.com" })).not.toBeInTheDocument(),
    );

    const reopen = () => sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    reopen();
    await waitFor(() => expect(browserOpenOrNavigate).toHaveBeenCalledTimes(1));
    reopen();
    expect(openFileViewer).toHaveBeenCalledExactlyOnceWith("src/a.ts");
    expect(browserOpenOrNavigate).toHaveBeenCalledTimes(1);
  });

  it("keeps a reopened file that was already on screen ahead of an earlier browser reopen", async () => {
    writeSessionWorkspaceState("conv_ahead", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    browserHasView.mockResolvedValue({ exists: true, url: "https://example.com/" });
    const { onRightRailTabChange, openFileViewer, rerender } = renderWorkspace({
      conversationId: "conv_ahead",
      showBrowserTab: true,
      rightRailTab: "browser",
      openFiles: ["src/a.ts"],
    });
    await screen.findByRole("tab", { name: "example.com" });
    fireEvent.click(screen.getByRole("button", { name: "Close a.ts" }));
    fireEvent.click(screen.getByRole("button", { name: "Close example.com" }));
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "example.com" })).not.toBeInTheDocument(),
    );
    // The file is opened again from the file tree, so it's the tab on screen.
    rerender({ openFiles: ["src/a.ts"], selectedFilePath: "src/a.ts" });
    let finishReopen: (result: { ok: boolean }) => void = () => {};
    browserOpenOrNavigate.mockReturnValueOnce(
      new Promise((resolve) => {
        finishReopen = resolve;
      }),
    );
    const reopen = () => sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    reopen();
    await waitFor(() => expect(browserOpenOrNavigate).toHaveBeenCalled());
    reopen();
    expect(openFileViewer).toHaveBeenCalledWith("src/a.ts");
    onRightRailTabChange.mockClear();

    await act(async () => finishReopen({ ok: true }));
    expect(onRightRailTabChange).not.toHaveBeenCalledWith("browser");
  });

  it("keeps a file picked again while a browser tab reopens, after picking another", async () => {
    writeSessionWorkspaceState("conv_aba", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    browserHasView.mockResolvedValue({ exists: true, url: "https://example.com/" });
    const { onRightRailTabChange, rerender } = renderWorkspace({
      conversationId: "conv_aba",
      showBrowserTab: true,
      rightRailTab: "browser",
      openFiles: ["src/a.ts", "src/b.ts"],
    });
    await screen.findByRole("tab", { name: "example.com" });
    fireEvent.click(screen.getByRole("button", { name: "Close example.com" }));
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "example.com" })).not.toBeInTheDocument(),
    );
    rerender({ selectedFilePath: "src/a.ts" });
    let finish: (result: { ok: boolean }) => void = () => {};
    browserOpenOrNavigate.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    rerender({ selectedFilePath: "src/b.ts" });
    rerender({ selectedFilePath: "src/a.ts" });
    const callsBefore = onRightRailTabChange.mock.calls.length;
    await act(async () => finish({ ok: true }));
    expect(onRightRailTabChange.mock.calls.slice(callsBefore)).not.toContainEqual(["browser"]);
  });

  it("keeps the browser on screen when a file was shown and closed while another tab reopens", async () => {
    writeSessionWorkspaceState("conv_file_between", {
      openBrowsers: ["browser-1", "browser-2"],
      selectedBrowserId: "browser-1",
    });
    browserHasView.mockImplementation(async (viewId: string) => ({
      exists: true,
      url: viewId.endsWith("browser-1") ? "https://one.example/" : "https://two.example/",
    }));
    const { rerender } = renderWorkspace({
      conversationId: "conv_file_between",
      showBrowserTab: true,
      rightRailTab: "browser",
      openFiles: ["src/f.ts"],
    });
    await screen.findByRole("tab", { name: "two.example" });
    fireEvent.click(screen.getByRole("button", { name: "Close two.example" }));
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "two.example" })).not.toBeInTheDocument(),
    );
    let finish: (result: { ok: boolean }) => void = () => {};
    browserOpenOrNavigate.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    await waitFor(() => expect(browserOpenOrNavigate).toHaveBeenCalled());
    // The user shows a file and closes it again, back on the first browser tab.
    rerender({ openFiles: ["src/f.ts"], selectedFilePath: "src/f.ts" });
    rerender({ openFiles: [], selectedFilePath: null });
    await act(async () => finish({ ok: true }));

    expect(await screen.findByRole("tab", { name: "one.example" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("leaves a file its viewer kept open out of the reopen history", () => {
    const { openFileViewer } = renderWorkspace({
      conversationId: "conv_kept_open",
      openFiles: ["src/a.ts"],
      selectedFilePath: "src/a.ts",
      // The viewer's unsaved-changes dialog was answered with Keep editing.
      fileGuard: () => {},
    });
    fireEvent.click(screen.getByRole("button", { name: "Close a.ts" }));
    sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    expect(openFileViewer).not.toHaveBeenCalled();
  });

  it("reopens closed tabs newest first, loading a browser tab's last page", async () => {
    writePinnedWorkspaceTabs(["files"]);
    writeSessionWorkspaceState("conv_reopen", {
      openBrowsers: ["browser-1"],
      selectedBrowserId: "browser-1",
    });
    browserHasView.mockResolvedValue({ exists: true, url: "https://example.com/" });
    const { openFileViewer, onRightRailTabChange, onReveal, rerender } = renderWorkspace({
      conversationId: "conv_reopen",
      showBrowserTab: true,
      rightRailTab: "browser",
      openPanels: ["changes"],
      openFiles: ["src/a.ts"],
    });
    await screen.findByRole("tab", { name: "example.com" });
    fireEvent.click(screen.getByRole("button", { name: "Close a.ts" }));
    fireEvent.click(screen.getByRole("button", { name: "Close Changes" }));
    fireEvent.click(screen.getByRole("button", { name: "Close example.com" }));
    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "example.com" })).not.toBeInTheDocument(),
    );

    const reopen = () => sendCommand({ command: "reopen-closed-tab", browserViewId: null });
    let finishBrowser: (result: { ok: boolean }) => void = () => {};
    browserOpenOrNavigate.mockReturnValueOnce(
      new Promise((resolve) => {
        finishBrowser = resolve;
      }),
    );
    reopen();
    // The view opens once the session's host is looked up.
    await waitFor(() =>
      expect(browserOpenOrNavigate).toHaveBeenCalledWith(
        expect.stringMatching(/^browser-tab:conv_reopen:/),
        "https://example.com/",
        undefined,
        { force: true },
      ),
    );
    reopen();
    expect(onRightRailTabChange).toHaveBeenLastCalledWith("changes");
    // Changes is on screen when the slower browser tab finishes, so it stays there.
    rerender({ rightRailTab: "changes" });
    await act(async () => finishBrowser({ ok: true }));
    expect(onRightRailTabChange).toHaveBeenLastCalledWith("changes");
    expect(await screen.findByRole("tab", { name: "example.com" })).toBeInTheDocument();
    reopen();
    reopen();
    expect(openFileViewer).toHaveBeenCalledExactlyOnceWith("src/a.ts");
    expect(onReveal).toHaveBeenCalledTimes(3);
  });
});
