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
import { type ReactNode, type RefObject, useEffect } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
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
import type * as SpaceRailTabsModule from "@/spaces/ui/SpaceRailTabs";
import { useCreateTerminal, useTerminals } from "@/hooks/useTerminals";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { readSideChatNames, saveSideChatNames } from "@/lib/sideChatNames";
import { AGENT_BROWSER_TAB_ID, browserViewId } from "@/lib/browserTabs";
import { emitBrowserActionRequest } from "@/lib/browserActionBus";
import { subagentTabId } from "@/lib/subagentTabs";
import type { Session } from "@/lib/types";
import { type FileNavigationGuard, FileViewerContext } from "./FileViewerContext";
import type { ShellCloseCallbacks } from "./WorkspacePanel";
import type { ChangedSort } from "./FlatFileList";
import type { RightRailTab } from "./railTabs";
import { TerminalFirstContextProvider, type TerminalFirstView } from "./TerminalFirstContext";
import {
  type DefaultWorkspaceTab,
  writeDefaultWorkspaceTab,
  writePinnedWorkspaceTabs,
} from "@/lib/workspaceTabPreferences";
import { resetDesktopCommandsForTests, useDesktopCommand } from "@/lib/desktopCommands";
import { WorkspacePanel } from "./WorkspacePanel";
import * as sideChatPane from "@/components/chat/SideChatPane";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import type * as CapabilitiesModule from "@/lib/capabilities";
import { openLinkInChromeBrowser, takeChromeBrowserLink } from "@/lib/chromeBrowserLinks";
import { writeDefaultBrowser } from "@/lib/linkOpenPreferences";
import type { ChromeBrowserPaneProps } from "@/components/ChromeBrowserPane/ChromeBrowserPane";
import { takeChromeBrowserNewTabs } from "@/lib/chromeBrowserCommands";
import { resetChromeBrowserTabsForTests } from "@/components/ChromeBrowserPane/useChromeBrowserTab";
import { chromeBrowserDesignTabId } from "@/components/ChromeBrowserPane/chromeBrowserDrawing";
import {
  closeTool,
  openTool,
  resetDesignTools,
} from "@/components/BrowserPane/designTools/core/designToolsStore";

const actualSideChatPane = await vi.importActual<typeof sideChatPane>(
  "@/components/chat/SideChatPane",
);

// The server info links read when they open; null leaves the cached value as it is.
const cachedInfo = vi.hoisted(() => ({ value: null as ServerInfo | null }));
vi.mock("@/lib/capabilities", async (importOriginal) => {
  const original = await importOriginal<typeof CapabilitiesModule>();
  return {
    ...original,
    getCachedServerInfo: () => cachedInfo.value ?? original.getCachedServerInfo(),
  };
});

function offerChromeBrowserToLinks() {
  cachedInfo.value = {
    ...FALLBACK_SERVER_INFO,
    features: { ...FALLBACK_SERVER_INFO.features, chrome_browser: true },
  };
}

// The rail's content children are exercised by their own suites; stub them so
// these tests focus on WorkspacePanel's own logic (the open-file/shell tab
// strips and the content branch that swaps FileViewer ↔ FilesPanel ↔ shell).
// Each stub renders a testid (plus, for FileViewer, the path it was asked to
// show) so we can prove which child mounted without dragging in Monaco / hook
// stacks / xterm.
const paneRenders = vi.hoisted(() => vi.fn());
vi.mock("./FileViewer", () => ({
  FileViewer: ({
    path,
    open,
    mediaActive,
    onExitFullScreen,
  }: {
    path: string;
    open: boolean;
    mediaActive: boolean;
    onExitFullScreen?: () => void;
  }) => {
    paneRenders("file");
    return (
      <div data-testid="file-viewer-stub" data-open={open} data-media-active={mediaActive}>
        {path}
        {onExitFullScreen && (
          <button type="button" onClick={onExitFullScreen}>
            Viewer Escape
          </button>
        )}
      </div>
    );
  },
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
// Stub pane rendering here; transport behavior is covered in ChromeBrowserPane.test.tsx.
const chromePane = vi.hoisted(() => ({ props: null as ChromeBrowserPaneProps | null }));
vi.mock("@/components/ChromeBrowserPane/ChromeBrowserPane", () => ({
  ChromeBrowserPane: (props: ChromeBrowserPaneProps) => {
    chromePane.props = props;
    return (
      <div data-testid="chrome-browser-pane-stub" data-read-only={String(props.readOnly)}>
        {props.conversationId}
      </div>
    );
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
// Tabs the space rail reports, for the cases that keep a space open; null uses the real hook.
const spaceRailTabs = vi.hoisted(() => ({
  value: null as { key: string; label: string }[] | null,
  // More of the rail's state, for cases that pick which space is selected and shown.
  state: null as Partial<SpaceRailTabsModule.SpaceRailTabState> | null,
}));
vi.mock("@/spaces/ui/SpaceRailTabs", async (importOriginal) => {
  const actual = await importOriginal<typeof SpaceRailTabsModule>();
  return {
    ...actual,
    useSpaceRailTabState: (...args: Parameters<typeof actual.useSpaceRailTabState>) => {
      const state = actual.useSpaceRailTabState(...args);
      const tabs = spaceRailTabs.value === null ? state.tabs : spaceRailTabs.value;
      return { ...state, tabs, ...spaceRailTabs.state };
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
const isSessionOwnerMock = vi.hoisted(() => vi.fn((): boolean | null => true));
vi.mock("@/hooks/usePermissions", async (importOriginal) => ({
  ...(await importOriginal<typeof UsePermissionsModule>()),
  useCanEdit: () => canEditMock(),
  useIsSessionOwner: () => isSessionOwnerMock(),
}));
const isMobileMock = vi.hoisted(() => vi.fn(() => false));
vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: () => isMobileMock() }));

const useTerminalsMock = vi.mocked(useTerminals);
const useCreateTerminalMock = vi.mocked(useCreateTerminal);
const useSessionAgentMock = vi.mocked(useSessionAgent);

beforeEach(() => {
  vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  // The Chrome rail keeps sessions' pending tabs and queued requests in module state.
  resetChromeBrowserTabsForTests();
  vi.clearAllMocks();
  vi.restoreAllMocks();
  isMobileMock.mockReturnValue(false);
  canEditMock.mockReturnValue(true);
  isSessionOwnerMock.mockReturnValue(true);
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
function fileViewerContextWithGuard(guardFileNavigation: FileNavigationGuard) {
  return {
    openFile: vi.fn(),
    guardFileNavigation,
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
/** Choose Open new > Chrome browser in the rail. */
async function openNewChromeBrowser() {
  fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
  fireEvent.click(await screen.findByRole("menuitem", { name: "Chrome browser" }));
}

function renderWorkspace(
  initialOverrides: {
    conversationId?: string;
    rootSessionId?: string;
    contained?: boolean;
    toolStripHost?: HTMLElement;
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
    showChromeBrowser?: boolean;
    chromeBrowserPending?: boolean;
    openTerminals?: string[];
    selectedTerminalKey?: string | null;
    maximized?: boolean;
    liveness?: SessionLiveness;
    pending?: boolean;
    open?: boolean;
    animateVisibility?: boolean;
    resizing?: boolean;
    inert?: boolean;
    masked?: boolean;
    mobileSideChatsOpen?: boolean;
    queryClient?: QueryClient;
    initialPath?: string;
    withHide?: boolean;
    permissionLevel?: number | null;
    /** The main session's Chat/Terminal choice; omitted means not terminal-first. */
    mainView?: TerminalFirstView;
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
  const tree = () => (
    <TerminalFirstContextProvider
      value={{
        isClaudeNative: false,
        isNativeWrapper: overrides.mainView !== undefined,
        isTerminalFirst: overrides.mainView !== undefined,
        isShellView: false,
        view: overrides.mainView ?? "chat",
        terminalViewKey: null,
        setView: vi.fn(),
        terminalsAvailable: overrides.mainView !== undefined,
        terminalStartingUp: false,
      }}
    >
      <TooltipProvider delayDuration={0}>
        <WorkspacePanel
          conversationId={overrides.conversationId ?? "conv_ws"}
          contained={overrides.contained}
          toolStripHost={overrides.toolStripHost}
          keyboardTarget={overrides.keyboardTarget}
          width={overrides.width ?? 360}
          open={overrides.open}
          animateVisibility={overrides.animateVisibility}
          resizing={overrides.resizing}
          inert={overrides.inert}
          masked={overrides.masked}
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
          showChromeBrowser={overrides.showChromeBrowser}
          chromeBrowserPending={overrides.chromeBrowserPending}
          onReveal={onReveal}
          onHide={overrides.withHide === false ? undefined : onHide}
          changedCount={overrides.changedCount ?? 0}
          subagentsWorking={0}
          agentCount={1}
          rootSessionId={overrides.rootSessionId ?? null}
          selectedFilePath={overrides.selectedFilePath ?? null}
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
    </TerminalFirstContextProvider>
  );
  const fileViewerContext =
    initialOverrides.fileGuard && fileViewerContextWithGuard(initialOverrides.fileGuard);
  // The panel reads session snapshots and renders router links.
  const Providers = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialOverrides.initialPath ?? "/"]}>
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

describe("WorkspacePanel warm-switch mask", () => {
  it("parks rail focus on the placeholder while masked and restores it when the mask lifts", () => {
    const { rerender } = renderWorkspace({ open: true, rightRailTab: "files" });
    const rail = document.querySelector<HTMLElement>('aside[aria-label="Workspace"]')!;
    const inner = rail.querySelector<HTMLElement>("[data-workspace-panel-inner]")!;
    const strip = inner.querySelector<HTMLElement>(".workspace-tab-strip")!;
    act(() => strip.focus());
    expect(document.activeElement).toBe(strip);
    expect(inner).not.toHaveClass("[content-visibility:hidden]");

    rerender({ masked: true });

    expect(inner).toHaveClass("[content-visibility:hidden]");
    const placeholder = screen.getByText("Loading workspace…").parentElement!;
    expect(placeholder).toHaveAttribute("role", "status");
    expect(document.activeElement).toBe(placeholder);

    rerender({ masked: false });

    expect(inner).not.toHaveClass("[content-visibility:hidden]");
    expect(screen.queryByText("Loading workspace…")).toBeNull();
    // Focus went back into the rail rather than falling to the page body.
    expect(rail.contains(document.activeElement)).toBe(true);
    expect(document.activeElement).not.toBe(document.body);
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

  it("keeps the rail open on its page when the user closes the last open tab", () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { rerender, onHide } = renderWorkspace({
      selectedFilePath: "README.md",
      openFiles: ["README.md"],
    });

    fireEvent.click(screen.getByRole("button", { name: "Close README.md" }));
    rerender({ openFiles: [], selectedFilePath: null });
    expect(onHide).not.toHaveBeenCalled();
  });

  it("closes spaces with Close all tabs and with their own close button", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const close = vi.fn();
    const tabs = [{ key: "space:g1", label: "Board" }];
    spaceRailTabs.state = { tabs, canClose: true, close };
    try {
      const { rerender } = renderWorkspace({
        selectedFilePath: "README.md",
        openFiles: ["README.md"],
      });
      fireEvent.contextMenu(screen.getByTitle("README.md"));
      fireEvent.click(await screen.findByRole("menuitem", { name: "Close all tabs" }));
      expect(close).toHaveBeenCalledWith("space:g1");

      close.mockClear();
      spaceRailTabs.state = { tabs, canClose: true, close, selected: "space:g1" };
      rerender({ rightRailTab: "space" });
      fireEvent.click(screen.getByRole("button", { name: "Hide from this session" }));
      expect(close).toHaveBeenCalledWith("space:g1");
    } finally {
      spaceRailTabs.state = null;
    }
  });

  it("runs a space once: in the rail on a desktop, only in its drawer on a phone", () => {
    let mounted = 0;
    function CountedSpace() {
      useEffect(() => {
        mounted += 1;
        return () => {
          mounted -= 1;
        };
      }, []);
      return <div data-testid="counted-space" />;
    }
    const rail = (mobileOpen: boolean) => ({
      tabs: [{ key: "space:g1", label: "Board" }],
      selected: "space:g1",
      loading: false,
      mobileOpen,
      render: () => <CountedSpace />,
    });
    spaceRailTabs.state = rail(false);
    try {
      const { rerender } = renderWorkspace({
        rightRailTab: "space",
        openFiles: [],
        selectedFilePath: null,
      });
      expect(mounted).toBe(1);

      // On a phone the hidden rail keeps the selection but not a second runtime.
      isMobileMock.mockReturnValue(true);
      rerender({});
      expect(mounted).toBe(0);
      spaceRailTabs.state = rail(true);
      rerender({});
      expect(mounted).toBe(1);
      spaceRailTabs.state = rail(false);
      rerender({});
      expect(mounted).toBe(0);

      // Back on a desktop, the selected space shows in the rail again.
      isMobileMock.mockReturnValue(false);
      rerender({});
      expect(mounted).toBe(1);
    } finally {
      spaceRailTabs.state = null;
    }
  });

  it("closes the open tabs beside a pinned page with the panel picker's Close other tabs", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { onCloseFile } = renderWorkspace({ rightRailTab: "files", openFiles: ["README.md"] });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
    expect(onCloseFile).toHaveBeenCalledWith("README.md");
  });

  it("asks a bulk close to end a shell again only once its earlier close is over", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { rerender, onCloseTerminal, onCloseTerminals } = renderWorkspace({
      openFiles: ["README.md"],
      openTerminals: ["terminal:zsh"],
    });
    const closeOthersThanReadme = async () => {
      fireEvent.contextMenu(screen.getByTitle("README.md"));
      fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
    };

    // Confirmed and still being killed: a bulk close doesn't ask for it again.
    fireEvent.click(screen.getByRole("button", { name: "Close zsh" }));
    const closing = onCloseTerminal.mock.calls[0][1] as ShellCloseCallbacks;
    // The confirmation dialog closing renders the rail again.
    closing.onConfirmed?.();
    rerender({});
    await closeOthersThanReadme();
    expect(onCloseTerminals).not.toHaveBeenCalled();

    // The kill failed, so a bulk close may try it again.
    closing.onFailed?.("terminal:zsh");
    rerender({});
    await closeOthersThanReadme();
    expect(onCloseTerminals.mock.calls.map(([keys]) => keys)).toEqual([["terminal:zsh"]]);

    // Once its tab leaves, a shell listed again under the same key starts over.
    (onCloseTerminals.mock.calls[0][1] as ShellCloseCallbacks).onConfirmed?.();
    rerender({ openTerminals: [] });
    rerender({ openTerminals: ["terminal:zsh"] });
    await closeOthersThanReadme();
    expect(onCloseTerminals).toHaveBeenCalledTimes(2);

    // So does one in another session, even under the same key.
    (onCloseTerminals.mock.calls[1][1] as ShellCloseCallbacks).onConfirmed?.();
    rerender({ conversationId: "conv_other" });
    // The switch clears the record after its render; the next render reads it cleared.
    rerender({});
    await closeOthersThanReadme();
    expect(onCloseTerminals).toHaveBeenCalledTimes(3);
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

  it("keeps a search focus request until the reopened rail's input takes focus", () => {
    // A frame queue that honours cancellation, as the browser's does.
    const frames = new Map<number, FrameRequestCallback>();
    let lastFrame = 0;
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
      frames.set(++lastFrame, callback);
      return lastFrame;
    });
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation((id) => frames.delete(id));
    const runFrame = () => {
      const [id, callback] = [...frames][0] ?? [];
      if (id === undefined || callback === undefined) return;
      frames.delete(id);
      act(() => callback(0));
    };
    const { view, rerender } = renderWorkspace({
      showContentSearch: true,
      rightRailTab: "content-search",
      open: true,
    });
    const input = screen.getByTestId("content-search-stub");
    const focus = vi.spyOn(input, "focus");
    const press = (init: object, target: Window | Element = window) =>
      act(() => {
        fireEvent.keyDown(target, init);
      });
    const chord = { code: "KeyF", ctrlKey: true, shiftKey: true };

    // Retry: a first try refused by a still-hidden input, which fast local runs never hit.
    focus.mockImplementationOnce(() => {});
    press(chord);
    expect(frames.size).toBe(1);
    runFrame();
    expect(input).toHaveFocus();

    // Repeat: pressing the shortcut again mid-retry keeps the request instead of cancelling it.
    act(() => input.blur());
    focus.mockImplementationOnce(() => {});
    press(chord);
    press(chord);
    runFrame();
    expect(input).toHaveFocus();

    // Inert: acting in the composer while the rail is inert, as after a resize, keeps focus there.
    const composer = document.createElement("textarea");
    document.body.append(composer);
    act(() => input.blur());
    focus.mockImplementationOnce(() => {});
    press(chord);
    rerender({ inert: true });
    act(() => {
      fireEvent.pointerDown(composer);
      composer.focus();
    });
    rerender({ inert: false });
    runFrame();
    expect(composer).toHaveFocus();
    composer.remove();

    // Narrow window: a request made while the rail is inert focuses search once it is usable.
    act(() => document.body.focus());
    rerender({ inert: true });
    press(chord);
    expect(frames.size).toBe(0);
    rerender({ inert: false });
    expect(input).toHaveFocus();

    // Abandonment: a click away, and a window-capture shortcut that stops propagation elsewhere.
    const stopPropagation = (event: Event) => event.stopPropagation();
    window.addEventListener("keydown", stopPropagation, true);
    for (const intervene of [
      () => act(() => void fireEvent.pointerDown(document.body)),
      () => press({ code: "KeyB", ctrlKey: true }, document.body),
    ]) {
      act(() => input.blur());
      focus.mockImplementationOnce(() => {});
      press(chord);
      expect(frames.size).toBe(1);
      intervene();
      runFrame();
      expect(input).not.toHaveFocus();
    }
    window.removeEventListener("keydown", stopPropagation, true);

    // Bound: an input that never takes focus is tried exactly 10 times, not forever.
    focus.mockClear();
    focus.mockImplementation(() => {});
    press(chord);
    expect(frames.size).toBe(1);
    while (frames.size > 0 && focus.mock.calls.length < 100) runFrame();
    expect(focus).toHaveBeenCalledTimes(10);

    // Cleanup: unmounting mid-retry leaves no frame to run against a gone panel.
    press(chord);
    expect(frames.size).toBe(1);
    view.unmount();
    expect(frames.size).toBe(0);
  });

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
    expect(screen.queryByRole("button", { name: /^Close (?!right panel$)/ })).toBeNull();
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

  it("keeps browser viewing but hides shell creation at read permission", async () => {
    declaresShell();
    renderWorkspace({ showBrowserTab: true, permissionLevel: 1 });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    expect(await screen.findByRole("menuitem", { name: "Browser" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /shell/i })).toBeNull();
  });

  it("leaves the Chrome browser out of the menu where the server doesn't offer it", async () => {
    declaresShell();
    renderWorkspace({});

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    await screen.findByRole("menuitem", { name: /shell \(zsh\)/i });

    expect(screen.queryByRole("menuitem", { name: "Chrome browser" })).toBeNull();
  });

  it("opens the Chrome browser as a tab from the menu", async () => {
    const { onRightRailTabChange } = renderWorkspace({ showChromeBrowser: true });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Chrome browser" }));

    expect(onRightRailTabChange).toHaveBeenCalledWith("chrome-browser");
    expect(await screen.findByRole("tab", { name: "Chrome browser" })).toBeInTheDocument();
    // A first open leaves it to the host's own tabs.
    expect(takeChromeBrowserNewTabs("conv_ws")).toEqual([]);

    // Asked again, twice, before the host has listed its tabs: one new tab, shown meanwhile.
    await openNewChromeBrowser();
    await openNewChromeBrowser();
    expect(takeChromeBrowserNewTabs("conv_ws")).toEqual([{ requestId: expect.any(String) }]);
    expect(screen.getAllByRole("tab", { name: "New tab" })).toHaveLength(1);
  });

  it("asks the Chrome browser opened from the menu to focus its address bar once", async () => {
    renderWorkspace({ showChromeBrowser: true, rightRailTab: "chrome-browser" });
    expect(screen.queryByTestId("chrome-browser-pane-stub")).toBeNull();

    await openNewChromeBrowser();
    expect(chromePane.props?.focusAddress).toBe(true);

    act(() => chromePane.props?.onFocused?.());
    expect(chromePane.props?.focusAddress).toBe(false);

    // A new tab after that is the pane's own to focus, once the host is asked for it.
    await openNewChromeBrowser();
    expect(chromePane.props?.focusAddress).toBe(false);
  });

  it("drops the address bar's focus when the Chrome browser is left before its page shows", async () => {
    const { rerender } = renderWorkspace({
      showChromeBrowser: true,
      rightRailTab: "chrome-browser",
    });
    await openNewChromeBrowser();
    expect(chromePane.props?.focusAddress).toBe(true);

    rerender({ rightRailTab: "files" });
    rerender({ rightRailTab: "chrome-browser" });

    expect(chromePane.props?.focusAddress).toBe(false);
  });

  it("drops the address bar's focus when the session changes with the Chrome browser shown", async () => {
    writeSessionWorkspaceState("conv_other", { chromeBrowserOpen: true });
    const { rerender } = renderWorkspace({
      showChromeBrowser: true,
      rightRailTab: "chrome-browser",
    });
    await openNewChromeBrowser();
    expect(chromePane.props?.focusAddress).toBe(true);

    rerender({ conversationId: "conv_other" });
    expect(chromePane.props?.conversationId).toBe("conv_other");
    rerender({ conversationId: "conv_ws" });

    expect(chromePane.props?.conversationId).toBe("conv_ws");
    expect(chromePane.props?.focusAddress).toBe(false);
  });

  it("closes the Chrome browser's restored tab", async () => {
    writeSessionWorkspaceState("conv_ws", { chromeBrowserOpen: true });
    const { onRightRailTabChange } = renderWorkspace({
      showChromeBrowser: true,
      rightRailTab: "chrome-browser",
    });

    expect(screen.getByTestId("chrome-browser-pane-stub")).toHaveAttribute(
      "data-read-only",
      "false",
    );

    fireEvent.click(screen.getByRole("button", { name: "Close Chrome browser" }));

    await waitFor(() =>
      expect(screen.queryByRole("tab", { name: "Chrome browser" })).not.toBeInTheDocument(),
    );
    expect(screen.queryByTestId("chrome-browser-pane-stub")).toBeNull();
    expect(onRightRailTabChange).toHaveBeenCalledWith("files");
  });

  it("keeps the restored Chrome browser tab while the server's offer loads", async () => {
    writeSessionWorkspaceState("conv_ws", { chromeBrowserOpen: true });
    const { onRightRailTabChange, rerender } = renderWorkspace({
      showChromeBrowser: false,
      chromeBrowserPending: true,
      rightRailTab: "chrome-browser",
    });

    rerender({ showChromeBrowser: true, chromeBrowserPending: false });

    expect(await screen.findByTestId("chrome-browser-pane-stub")).toBeInTheDocument();
    expect(onRightRailTabChange).not.toHaveBeenCalled();
  });

  it("keeps an owner's restored Chrome browser tab while ownership loads", async () => {
    isSessionOwnerMock.mockReturnValue(null);
    writeSessionWorkspaceState("conv_ws", { chromeBrowserOpen: true });
    const { onRightRailTabChange, rerender } = renderWorkspace({
      showChromeBrowser: true,
      rightRailTab: "chrome-browser",
    });
    expect(screen.queryByTestId("chrome-browser-pane-stub")).toBeNull();

    isSessionOwnerMock.mockReturnValue(true);
    rerender({});

    expect(await screen.findByTestId("chrome-browser-pane-stub")).toBeInTheDocument();
    expect(onRightRailTabChange).not.toHaveBeenCalled();
  });

  describe("Chrome tabs in the rail", () => {
    const TABS = [
      { id: "t1", title: "Docs", url: "https://example.com/docs" },
      { id: "t2", title: "", url: "https://docs.example.org/guide" },
      { id: "t3", title: "about:blank", url: "about:blank" },
    ];
    beforeEach(() => {
      chromePane.props = null;
    });

    function renderChromeTabs(tabs = TABS) {
      writeSessionWorkspaceState("conv_ws", { chromeBrowserOpen: true, chromeBrowserTabs: tabs });
      return renderWorkspace({ showChromeBrowser: true, rightRailTab: "chrome-browser" });
    }
    const railTab = (name: string) => screen.getByRole("tab", { name });
    const report = (
      tabs: typeof TABS,
      shownTabId: string | null,
      extra: {
        tabControls?: boolean;
        /** The host's answers: request id -> the tab it opened. */
        opened?: Record<string, string>;
        failed?: { action: "close_tab"; tabId: string };
      } = {},
    ) =>
      act(() => {
        chromePane.props?.onTabsChange?.({
          tabs,
          shownTabId,
          tabControls: extra.tabControls ?? true,
          firstOfConnection: false,
          requests: { opened: extra.opened ?? {}, failed: [] },
          ...(extra.failed === undefined ? {} : { failed: extra.failed }),
        });
      });
    const closing = () => readSessionWorkspaceState("conv_ws").closingChromeBrowserTabs ?? [];

    it("shows each Chrome tab the host listed as its own rail tab", () => {
      renderChromeTabs();

      expect(railTab("Docs")).toHaveAttribute("aria-selected", "true");
      expect(railTab("docs.example.org")).toHaveAttribute("aria-selected", "false");
      expect(railTab("New tab")).toHaveAttribute("aria-selected", "false");
      expect(screen.queryByRole("tab", { name: "Chrome browser" })).toBeNull();
      expect(chromePane.props?.pickedTabId).toBeNull();

      // Listed in another order, as after a reconnect, they keep their place; a new one goes last.
      report([{ id: "t4", title: "Notes", url: "https://example.net/" }, ...TABS].reverse(), "t1");
      expect(
        screen
          .getAllByRole("tab")
          .map((tab) => tab.getAttribute("aria-label"))
          .filter((label) => ["Docs", "docs.example.org", "New tab", "Notes"].includes(label!)),
      ).toEqual(["Docs", "docs.example.org", "New tab", "Notes"]);
    });

    it("asks the pane for the Chrome tab picked in the rail, until the host shows it", () => {
      const { onRightRailTabChange } = renderChromeTabs();

      fireEvent.click(railTab("docs.example.org"));

      expect(onRightRailTabChange).toHaveBeenCalledWith("chrome-browser");
      expect(chromePane.props?.pickedTabId).toBe("t2");
      expect(railTab("docs.example.org")).toHaveAttribute("aria-selected", "true");
      report(TABS, "t2");
      expect(chromePane.props?.pickedTabId).toBeNull();
      expect(railTab("docs.example.org")).toHaveAttribute("aria-selected", "true");
      // Restored with the session.
      expect(readSessionWorkspaceState("conv_ws").shownChromeBrowserTab).toBe("t2");
    });

    it("follows the tabs the pane reports, and an older host's single tab", () => {
      renderChromeTabs();

      report([...TABS, { id: "t4", title: "Notes", url: "https://example.net/" }], "t4");
      expect(railTab("Notes")).toHaveAttribute("aria-selected", "true");
      expect(readSessionWorkspaceState("conv_ws").chromeBrowserTabs).toHaveLength(4);

      report(TABS, "t1", { tabControls: false });
      expect(screen.getByRole("tab", { name: "Chrome browser" })).toBeInTheDocument();
      expect(screen.queryByRole("tab", { name: "Docs" })).toBeNull();
    });

    it("closes a Chrome tab on the host and shows the one before it, as Browser pages do", () => {
      renderChromeTabs();
      fireEvent.click(railTab("docs.example.org"));

      fireEvent.click(screen.getByRole("button", { name: "Close docs.example.org" }));

      expect(closing()).toEqual(["t2"]);
      expect(screen.queryByRole("tab", { name: "docs.example.org" })).toBeNull();
      expect(railTab("Docs")).toHaveAttribute("aria-selected", "true");
      expect(chromePane.props?.pickedTabId).toBe("t1");
      // The host still lists it until Chrome closes it; once it doesn't, the close is done.
      report(TABS, "t1");
      expect(screen.queryByRole("tab", { name: "docs.example.org" })).toBeNull();
      report([TABS[0], TABS[2]], "t1");
      expect(closing()).toEqual([]);
    });

    it("closes the Chrome browser with its last Chrome tab once the host has", () => {
      const { onRightRailTabChange } = renderChromeTabs([TABS[0]]);

      fireEvent(railTab("Docs"), new MouseEvent("auxclick", { bubbles: true, button: 1 }));

      // On screen, the pane stays to hear whether the host closed it.
      expect(closing()).toEqual(["t1"]);
      expect(screen.getByTestId("chrome-browser-pane-stub")).toBeInTheDocument();
      const replacement = { id: "b1", title: "about:blank", url: "about:blank" };
      report([replacement], "b1");

      expect(screen.queryByTestId("chrome-browser-pane-stub")).toBeNull();
      expect(onRightRailTabChange).toHaveBeenCalledWith("files");
    });

    it("brings the last Chrome tab back when the host can't close it", () => {
      renderChromeTabs([TABS[0]]);

      fireEvent.click(screen.getByRole("button", { name: "Close Docs" }));
      report([TABS[0]], "t1", { failed: { action: "close_tab", tabId: "t1" } });

      expect(railTab("Docs")).toHaveAttribute("aria-selected", "true");
      expect(closing()).toEqual([]);
      expect(screen.getByTestId("chrome-browser-pane-stub")).toBeInTheDocument();
    });

    it("closes the Chrome browser with its last Chrome tab at once when it isn't on screen", () => {
      writeSessionWorkspaceState("conv_ws", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: [TABS[0]],
      });
      renderWorkspace({ showChromeBrowser: true, rightRailTab: "files" });

      fireEvent.click(screen.getByRole("button", { name: "Close Docs" }));

      expect(screen.queryByRole("tab", { name: "Docs" })).toBeNull();
      expect(screen.queryByRole("tab", { name: "Chrome browser" })).toBeNull();
      // The close waits for the host the next time the Chrome browser opens.
      expect(closing()).toEqual(["t1"]);
    });

    it("closes every Chrome tab with Close all tabs, and the others with Close other tabs", async () => {
      renderChromeTabs();

      fireEvent.contextMenu(screen.getByTitle("New tab"));
      fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
      expect(closing()).toEqual(["t1", "t2"]);
      expect(railTab("New tab")).toHaveAttribute("aria-selected", "true");

      fireEvent.contextMenu(screen.getByTitle("New tab"));
      fireEvent.click(await screen.findByRole("menuitem", { name: "Close all tabs" }));
      expect(closing()).toEqual(["t1", "t2", "t3"]);
      report([{ id: "b1", title: "about:blank", url: "about:blank" }], "b1");
      expect(screen.queryByTestId("chrome-browser-pane-stub")).toBeNull();
    });

    it("shows a new Chrome tab from Open new in the rail until the host opens it", async () => {
      renderChromeTabs();
      await openNewChromeBrowser();
      await openNewChromeBrowser();

      // Asked twice before the host answered: one new tab.
      const asked = takeChromeBrowserNewTabs("conv_ws");
      expect(asked).toEqual([{ requestId: expect.any(String) }]);
      const tabs = screen.getAllByRole("tab", { name: "New tab" });
      expect(tabs).toHaveLength(2);
      expect(tabs[1]).toHaveAttribute("aria-selected", "true");
      expect(railTab("Docs")).toHaveAttribute("aria-selected", "false");

      // Picked away and back while it opens, it is still the tab shown once it does.
      fireEvent.click(railTab("Docs"));
      expect(railTab("Docs")).toHaveAttribute("aria-selected", "true");
      fireEvent.click(screen.getAllByRole("tab", { name: "New tab" })[1]);
      expect(screen.getAllByRole("tab", { name: "New tab" })[1]).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(chromePane.props?.pickedTabId).toBeNull();

      const opened = { id: "t4", title: "", url: "about:blank" };
      report([...TABS, opened], "t1", { opened: { [asked[0].requestId]: "t4" } });
      expect(screen.getAllByRole("tab", { name: "New tab" })).toHaveLength(2);
      expect(screen.getAllByRole("tab", { name: "New tab" })[1]).toHaveAttribute(
        "aria-selected",
        "true",
      );
      // Opened behind the tab the host shows: the pane is asked to switch to it.
      expect(chromePane.props?.pickedTabId).toBe("t4");
    });

    it("takes a new tab the host can't open off the rail", async () => {
      renderChromeTabs();
      fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Chrome browser" }));
      expect(screen.getAllByRole("tab", { name: "New tab" })).toHaveLength(2);

      act(() => chromePane.props?.onNewTabsDropped?.());

      expect(screen.getAllByRole("tab", { name: "New tab" })).toHaveLength(1);
      expect(railTab("Docs")).toHaveAttribute("aria-selected", "true");
    });

    it("lists Chrome tabs in the panel picker", async () => {
      renderChromeTabs();

      fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
      fireEvent.click(await screen.findByRole("menuitem", { name: /docs\.example\.org/ }));

      expect(chromePane.props?.pickedTabId).toBe("t2");
      expect(railTab("docs.example.org")).toHaveAttribute("aria-selected", "true");
    });
  });

  describe("links with Chrome browser as the default browser", () => {
    beforeEach(() => offerChromeBrowserToLinks());
    afterEach(() => {
      cachedInfo.value = null;
      takeChromeBrowserLink("conv_ws");
    });

    it.each([false, true])(
      "opens a link in the session's Chrome browser tab (saved Chrome tabs: %s)",
      async (savedTabs) => {
        // The pane opens it, with its deadline and fallbacks, even when the rail lists tabs.
        if (savedTabs) {
          writeSessionWorkspaceState("conv_ws", {
            chromeBrowserOpen: true,
            chromeBrowserTabs: [{ id: "t1", title: "Docs", url: "https://docs.example.org/" }],
          });
        }
        const { onRightRailTabChange } = renderWorkspace({ showChromeBrowser: true });

        let taken = false;
        act(() => {
          taken = openLinkInChromeBrowser("conv_ws", "https://wiki.example.com/page");
        });

        expect(taken).toBe(true);
        expect(onRightRailTabChange).toHaveBeenCalledWith("chrome-browser");
        const railTab = savedTabs ? "Docs" : "Chrome browser";
        expect(await screen.findByRole("tab", { name: railTab })).toBeInTheDocument();
        expect(takeChromeBrowserLink("conv_ws")).toBe("https://wiki.example.com/page");
        expect(takeChromeBrowserNewTabs("conv_ws")).toEqual([]);
      },
    );

    it("leaves a link to another browser where the viewer can't have the tab", () => {
      isSessionOwnerMock.mockReturnValue(false);
      renderWorkspace({ showChromeBrowser: true, permissionLevel: 1 });
      expect(openLinkInChromeBrowser("conv_ws", "https://wiki.example.com/page")).toBe(false);
      cleanup();

      // Nor can an admin without the owner grant, or anyone while ownership loads.
      for (const sessionOwner of [false, null]) {
        isSessionOwnerMock.mockReturnValue(sessionOwner);
        renderWorkspace({ showChromeBrowser: true, permissionLevel: 4 });
        expect(openLinkInChromeBrowser("conv_ws", "https://wiki.example.com/page")).toBe(false);
        cleanup();
      }
      isSessionOwnerMock.mockReturnValue(true);

      renderWorkspace({ showChromeBrowser: false });
      expect(openLinkInChromeBrowser("conv_ws", "https://wiki.example.com/page")).toBe(false);
    });
  });

  it.each([
    { viewer: "a reader", permissionLevel: 1, sessionOwner: false },
    { viewer: "an admin without the owner grant", permissionLevel: 4, sessionOwner: false },
    { viewer: "an admin whose ownership is loading", permissionLevel: 4, sessionOwner: null },
    { viewer: "a viewer whose access is loading", permissionLevel: null, sessionOwner: null },
  ])("offers $viewer no Chrome browser entry or tab", async ({ permissionLevel, sessionOwner }) => {
    isSessionOwnerMock.mockReturnValue(sessionOwner);
    declaresShell();
    writeSessionWorkspaceState("conv_ws", { chromeBrowserOpen: true });
    // A reader gets no shell entry, so the Browser item shows that the menu opened.
    renderWorkspace({
      showBrowserTab: true,
      showChromeBrowser: true,
      rightRailTab: "chrome-browser",
      permissionLevel,
    });

    expect(screen.queryByRole("tab", { name: "Chrome browser" })).toBeNull();
    expect(screen.queryByTestId("chrome-browser-pane-stub")).toBeNull();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    await screen.findByRole("menuitem", { name: "Browser" });
    expect(screen.queryByRole("menuitem", { name: "Chrome browser" })).toBeNull();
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

  it("focuses a new side chat composer after More tools closes", async () => {
    const previousHarness = useChatStore.getState().sessionHarness;
    vi.spyOn(sideChatPane, "SideChatPane").mockImplementation(actualSideChatPane.SideChatPane);
    useChatStore.setState({ sessionHarness: "openai-agents", sideChatComposers: {} });
    const host = document.body.appendChild(document.createElement("div"));
    onTestFinished(() => {
      useChatStore.setState({ sessionHarness: previousHarness, sideChatComposers: {} });
      host.remove();
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    queryClient.setQueryData(["session", "conv_ws"], { id: "conv_ws", sideChatAllowed: true });
    queryClient.setQueryData(["conversation", "conv_ws", "side_chats"], []);
    const { rerender } = renderWorkspace({ toolStripHost: host, queryClient });
    expect(readSessionWorkspaceState("conv_ws").openSideChats).toEqual([]);

    const trigger = within(host).getByRole("button", { name: "More tools" });
    await userEvent.click(trigger);
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Open Side chat" }));
      rerender({ rightRailTab: "sidechat" });
    });

    expect(screen.getByRole("textbox")).not.toHaveFocus();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    expect(screen.getByRole("textbox")).toHaveFocus();
    expect(trigger).not.toHaveFocus();
  });

  it("replaces the previous side chat immediately and focuses the new one after menu close", async () => {
    const previousHarness = useChatStore.getState().sessionHarness;
    useChatStore.setState({ sessionHarness: "openai-agents", sideChatComposers: {} });
    try {
      writeSessionWorkspaceState("conv_ws", {
        openSideChats: ["previous"],
        selectedSideChatId: "previous",
      });
      const { onRightRailTabChange } = renderWorkspace({
        rightRailTab: "sidechat",
        toolStripHost: document.createElement("div"),
      });
      expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("previous");

      fireEvent.pointerDown(await screen.findByRole("button", { name: "Open new" }), { button: 0 });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Side chat" }));

      const pendingId = screen.getByTestId("side-chat-pane-stub").firstChild?.textContent ?? "";
      expect(pendingId).toMatch(/^pending:/);
      expect(onRightRailTabChange).toHaveBeenCalledWith("sidechat");
      expect(useChatStore.getState().sideChatComposers[pendingId]?.autoFocus).toBeFalsy();
      await waitFor(() =>
        expect(useChatStore.getState().sideChatComposers).toEqual({
          [pendingId]: { text: "", files: [], autoFocus: true },
        }),
      );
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

    renderWorkspace({ toolStripHost: document.createElement("div") });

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

  it("ends the header with a Close right panel X after Full screen, only when it can hide", () => {
    const { rerender } = renderWorkspace();

    const fullScreen = screen.getByRole("button", { name: "Full screen" });
    const close = screen.getByRole("button", { name: "Close right panel" });
    expect(close.querySelector(".lucide-x")).not.toBeNull();
    // The X's tooltip wrapper sits in the header's control group, which ends Full screen, X.
    const controls = within(close.parentElement!.parentElement!).getAllByRole("button");
    expect(controls.slice(-2)).toEqual([fullScreen, close]);

    rerender({ withHide: false });
    expect(screen.queryByRole("button", { name: "Close right panel" })).toBeNull();
  });

  it("keeps the X in a full screen space only under the session tool strip", () => {
    spaceRailTabs.state = {
      tabs: [{ key: "space:g1", label: "Board" }],
      selected: "space:g1",
      loading: false,
      render: () => <div data-testid="full-screen-space" />,
    };
    try {
      const { rerender, onHide } = renderWorkspace({
        rightRailTab: "space",
        openFiles: [],
        selectedFilePath: null,
        maximized: true,
      });
      // Without the strip, the header's toggle beside Share closes the panel.
      expect(screen.queryByRole("button", { name: "Close right panel" })).toBeNull();
      // The strip hides that toggle, so the full screen space keeps its own X.
      rerender({ toolStripHost: document.createElement("div") });
      fireEvent.click(screen.getByRole("button", { name: "Close right panel" }));
      expect(onHide).toHaveBeenCalledTimes(1);
    } finally {
      spaceRailTabs.state = null;
    }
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

  it("keeps the browser tab when its close fails during Close all tabs", async () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { rerender, onCloseFile } = renderWorkspace({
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

  it.each([
    { viewer: "a reader", permissionLevel: 1, readOnly: "true" },
    { viewer: "an editor", permissionLevel: 2, readOnly: null },
  ])(
    "opens a restored side chat read-only only below edit access ($viewer)",
    ({ permissionLevel, readOnly }) => {
      const before = useChatStore.getState();
      useChatStore.setState({ sessionHarness: "codex-native" });
      try {
        writeSessionWorkspaceState("conv_ws", {
          openSideChats: ["conv_codex_side"],
          selectedSideChatId: "conv_codex_side",
        });
        renderWorkspace({ rightRailTab: "sidechat", permissionLevel });

        const pane = screen.getByTestId("side-chat-pane-stub");
        expect(pane).toHaveTextContent("conv_codex_side");
        // An editor leaves the decision to the pane, which knows whether the chat is closed.
        expect(pane.getAttribute("data-read-only")).toBe(readOnly);
      } finally {
        useChatStore.setState({ sessionHarness: before.sessionHarness });
      }
    },
  );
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

  it.each([
    ["new child", false, undefined, "pending", true, "Enter"],
    ["existing unnamed child", false, null, "pending", false, "Enter"],
    ["existing named child in drawer", true, "Saved", "pending", true, "Enter"],
    ["cancel with named child", false, "Saved", "pending", false, "Escape"],
    ["cancel with unnamed child in drawer", true, null, "pending", true, "Escape"],
    ["existing destination editor", false, "Saved", "destination", false, "Enter"],
    ["existing destination editor in drawer", true, null, "destination", false, "Escape"],
    ["untouched pending editor Enter", false, "Saved", "pending", false, "Enter", "untouched"],
    ["untouched pending editor blur", false, "Saved", "pending", false, "blur", "untouched"],
    [
      "remote destination rename untouched",
      false,
      "Saved",
      "destination",
      false,
      "Enter",
      "remote",
    ],
    [
      "remote destination rename edited",
      false,
      "Saved",
      "destination",
      false,
      "Enter",
      "remote edited",
    ],
  ] as const)(
    "keeps a name being typed while the pending tab's child is created (%s)",
    async (
      _scenario,
      mobile,
      destinationName,
      editor,
      selected,
      finish,
      edit: "typed" | "untouched" | "remote" | "remote edited" = "typed",
    ) => {
      vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user_a");
      isMobileMock.mockReturnValue(mobile);
      const previousHarness = useChatStore.getState().sessionHarness;
      useChatStore.setState({
        sessionHarness: "openai-agents",
        sideChatComposers: { "pending:one": { text: "question", files: [] } },
        sideChatDrafts: {},
      });
      // Hold only the fork's HTTP response; creation and runner binding stay real.
      let finishCreate = (_response: Response) => {};
      const forkResponse = new Promise<Response>((resolve) => {
        finishCreate = resolve;
      });
      const child = { id: "conv_fork", agent_id: "agent", status: "idle", created_at: 0 };
      const requests = vi
        .spyOn(identity, "authenticatedFetch")
        .mockImplementation(async (url, init) => {
          if (url === "/v1/sessions/conv_ws/fork") return forkResponse;
          if (url === "/v1/sessions/conv_ws")
            return new Response(
              JSON.stringify({
                id: "conv_ws",
                agent_id: "agent",
                status: "idle",
                created_at: 0,
                runner_id: "runner_parent",
                runner_online: true,
                side_chat_allowed: true,
              }),
            );
          if (url === "/v1/sessions/conv_fork" && init?.method === "PATCH") {
            return new Response(JSON.stringify({ ...child, runner_id: "runner_parent" }));
          }
          if (String(url).includes("/side_chats?"))
            return new Response(JSON.stringify({ data: [] }));
          throw new Error(`Unexpected request: ${String(url)}`);
        });
      try {
        writeSessionWorkspaceState("conv_ws", {
          openSideChats: ["pending:one"],
          selectedSideChatId: "pending:one",
        });
        renderWorkspace({ rightRailTab: "sidechat", mobileSideChatsOpen: true });
        const surface = mobile
          ? screen.getByTestId("side-chats-panel-drawer")
          : screen.getByRole("complementary", { name: "Workspace" });
        fireEvent.click(screen.getByRole("button", { name: "Start side chat" }));
        await waitFor(() =>
          expect(requests).toHaveBeenCalledWith("/v1/sessions/conv_ws/fork", expect.anything()),
        );
        if (destinationName !== undefined) {
          // Another window discovers the child; a local selection absorbs its stored tab.
          writeSessionWorkspaceState("conv_ws", {
            openSideChats: ["pending:one", "conv_fork"],
            selectedSideChatId: "pending:one",
          });
          if (destinationName !== null)
            saveSideChatNames("user_a", "conv_ws", { conv_fork: destinationName });
          fireEvent.click(within(surface).getByRole("tab", { name: "Side chat 1" }));
          if (!selected)
            fireEvent.click(
              within(surface).getByRole("tab", { name: destinationName ?? "Side chat 2" }),
            );
        }
        const editingLabel =
          editor === "pending" ? "Side chat 1" : (destinationName ?? "Side chat 2");
        const editingTab = within(surface).getByRole("tab", { name: editingLabel });
        if (!mobile && !selected) {
          fireEvent.contextMenu(editingTab);
          fireEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
        } else {
          fireEvent.doubleClick(editingTab);
        }
        const input = within(surface).getByRole("textbox", { name: "Side chat name" });
        await waitFor(() => expect(input).toHaveFocus());
        const edited = edit === "typed" || edit === "remote edited";
        if (edited) fireEvent.change(input, { target: { value: "Half typed" } });
        if (!selected)
          expect(readSessionWorkspaceState("conv_ws").selectedSideChatId).toBe("conv_fork");
        const savedName = edit.startsWith("remote") ? "Renamed elsewhere" : destinationName;
        if (edit.startsWith("remote")) {
          saveSideChatNames("user_a", "conv_ws", { conv_fork: "Renamed elsewhere" });
        }

        await act(async () => finishCreate(new Response(JSON.stringify(child))));
        await waitFor(() =>
          expect(readSessionWorkspaceState("conv_ws").openSideChats).toEqual(["conv_fork"]),
        );
        expect(within(surface).getByRole("textbox", { name: "Side chat name" })).toBe(input);
        expect(input).toHaveValue(edited ? "Half typed" : editingLabel);
        expect(input).toHaveFocus();
        const savedNames = savedName ? { conv_fork: savedName } : {};
        expect(readSideChatNames("user_a", "conv_ws")).toEqual(savedNames);
        if (finish === "blur") {
          const control = within(surface).getByRole("button", { name: "Full screen" });
          await userEvent.setup().click(control);
          await waitFor(() => expect(control).toHaveFocus());
        } else {
          fireEvent.keyDown(input, { key: finish });
        }
        const committed = finish !== "Escape" && edited;
        const label = committed ? "Half typed" : (savedName ?? "Side chat 1");
        const tab = within(surface).getByRole("tab", { name: label });
        if (finish !== "blur") await waitFor(() => expect(tab).toHaveFocus());
        expect(readSideChatNames("user_a", "conv_ws")).toEqual(
          committed ? { conv_fork: "Half typed" } : savedNames,
        );
      } finally {
        requests.mockRestore();
        useChatStore.setState({
          sessionHarness: previousHarness,
          sideChatComposers: {},
          sideChatDrafts: {},
        });
      }
    },
  );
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

  // At owner level the server decides: an admin has the level without owning the session.
  // A read-level panel (a viewer, or a closed or read-only sub-agent session) offers none.
  it.each([
    [true, 4, true],
    [false, 4, false],
    [true, 1, false],
  ])("offers a new side chat if the server allows it (%s, level %i)", (allowed, level, offered) => {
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
      sideChatAllowed: allowed,
    });
    try {
      renderWorkspace({
        rightRailTab: "sidechat",
        mobileSideChatsOpen: true,
        permissionLevel: level,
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

  it.each(["rail double-click", "drawer button"])("renames a side chat tab (%s)", async (entry) => {
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user_a");
    const mobile = entry.startsWith("drawer");
    isMobileMock.mockReturnValue(mobile);
    openTabs();
    renderWorkspace({ rightRailTab: "sidechat", mobileSideChatsOpen: true });
    const surface = mobile
      ? screen.getByTestId("side-chats-panel-drawer")
      : screen.getByRole("complementary", { name: "Workspace" });
    const startRename = async (name: string) => {
      const tab = within(surface).getByRole("tab", { name });
      if (entry === "drawer button") {
        fireEvent.click(within(surface).getByRole("button", { name: `Rename ${name}` }));
      } else {
        fireEvent.doubleClick(tab);
      }
      return within(surface).findByRole("textbox", { name: "Side chat name" });
    };

    const input = await startRename("Side chat 2");
    await waitFor(() => expect(input).toHaveFocus());
    fireEvent.change(input, { target: { value: "Auth bug" } });
    fireEvent.keyDown(input, { key: "Enter" });

    // The other tab keeps its number; the name is saved for this account only.
    const renamed = within(surface).getByRole("tab", { name: "Auth bug" });
    await waitFor(() => expect(renamed).toHaveFocus());
    expect(within(surface).getByRole("tab", { name: "Side chat 1" })).toBeInTheDocument();
    expect(readSideChatNames("user_a", "conv_ws")).toEqual({ conv_side_b: "Auth bug" });
    expect(readSessionWorkspaceState("conv_ws")).not.toHaveProperty("sideChatNames");

    // Escape leaves the name unchanged and returns to the tab.
    const again = await startRename("Auth bug");
    fireEvent.change(again, { target: { value: "Discarded" } });
    fireEvent.keyDown(again, { key: "Escape" });
    const tab = within(surface).getByRole("tab", { name: "Auth bug" });
    await waitFor(() => expect(tab).toHaveFocus());
    if (entry === "rail double-click") {
      const blurred = await startRename("Auth bug");
      fireEvent.change(blurred, { target: { value: "Saved on blur" } });
      const control = within(surface).getByRole("button", { name: "Full screen" });
      await userEvent.setup().click(control);
      expect(within(surface).getByRole("tab", { name: "Saved on blur" })).toBeInTheDocument();
      expect(readSideChatNames("user_a", "conv_ws")).toEqual({ conv_side_b: "Saved on blur" });
      await waitFor(() => expect(control).toHaveFocus());
    }
  });

  it("gates rename until identity resolves and cancels it when the account changes", () => {
    const userId = vi.spyOn(identity, "getCurrentUserId").mockReturnValue(null);
    openTabs();
    const { rerender } = renderWorkspace({ rightRailTab: "sidechat" });
    fireEvent.doubleClick(screen.getByRole("tab", { name: "Side chat 2" }));
    expect(screen.queryByRole("textbox", { name: "Side chat name" })).toBeNull();
    userId.mockReturnValue("user_a");
    rerender({});
    fireEvent.doubleClick(screen.getByRole("tab", { name: "Side chat 2" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Side chat name" }), {
      target: { value: "Private draft" },
    });
    userId.mockReturnValue("user_b");
    rerender({});
    expect(screen.queryByRole("textbox", { name: "Side chat name" })).toBeNull();
    expect(screen.getByRole("tab", { name: "Side chat 2" })).toBeInTheDocument();
    expect(readSideChatNames("user_b", "conv_ws")).toEqual({});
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

describe("WorkspacePanel side chat view mode", () => {
  const agentTerminal = {
    id: "terminal_claude_main",
    name: "main",
    session: "claude",
    running: true,
  };
  beforeEach(() => {
    writeSessionWorkspaceState("conv_ws", {
      openSideChats: ["conv_side"],
      selectedSideChatId: "conv_side",
    });
    useTerminalsMock.mockImplementation((sessionId) => ({
      terminals: sessionId === "conv_side" ? [agentTerminal] : [],
      isLoading: false,
      error: null,
    }));
  });

  it("shows the side chat's own terminal while the main session is in Terminal view", async () => {
    const { rerender } = renderWorkspace({ rightRailTab: "sidechat", mainView: "terminal" });

    expect(await screen.findByTestId("terminal-view-stub")).toHaveTextContent(
      "terminal_claude_main",
    );
    // The chat stays mounted behind the terminal so its drafts and queue survive.
    const chat = screen.getByTestId("side-chat-pane-stub").parentElement!;
    expect(chat).toHaveClass("hidden");
    expect(chat).toHaveAttribute("inert");

    rerender({ mainView: "chat" });
    expect(screen.queryByTestId("terminal-view-stub")).toBeNull();
    expect(screen.getByTestId("side-chat-pane-stub").parentElement).not.toHaveClass("hidden");
    expect(screen.getByTestId("side-chat-pane-stub").parentElement).not.toHaveAttribute("inert");
  });

  it.each([
    ["the main session is not terminal-first", undefined, "conv_side"],
    ["the side chat has no agent terminal", "terminal" as const, "conv_other_side"],
  ])("keeps the chat when %s", (_case, mainView, childId) => {
    writeSessionWorkspaceState("conv_ws", {
      openSideChats: [childId],
      selectedSideChatId: childId,
    });
    renderWorkspace({ rightRailTab: "sidechat", mainView });

    expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent(childId);
    expect(screen.getByTestId("side-chat-pane-stub").parentElement).not.toHaveClass("hidden");
    expect(screen.queryByTestId("terminal-view-stub")).toBeNull();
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

  it("restores the last normal side-chat draft after visiting a subagent without creating tabs", async () => {
    const drafts = ["pending:a", "pending:b"];
    writeSessionWorkspaceState("conv_ws", {
      openSideChats: drafts,
      selectedSideChatId: drafts[1],
    });
    const host = document.body.appendChild(document.createElement("div"));
    onTestFinished(() => host.remove());
    const { rerender } = renderWorkspace({
      rightRailTab: "sidechat",
      toolStripHost: host,
      queryClient: clientWithSubagent(),
    });
    const rail = screen.getByRole("complementary", { name: "Workspace" });
    expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent(drafts[1]);
    expect(within(rail).getAllByRole("tab", { name: /^Side chat/ })).toHaveLength(drafts.length);

    act(() => {
      useChatStore.setState({ sideChatToOpen: { childId: SUBAGENT_TAB, parentId: "conv_ws" } });
    });
    expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_child");

    fireEvent.click(within(host).getByRole("button", { name: "Files" }));
    rerender({ rightRailTab: "files" });
    await userEvent.click(within(host).getByRole("button", { name: "More tools" }));
    await userEvent.click(screen.getByRole("button", { name: "Open Side chat" }));
    rerender({ rightRailTab: "sidechat" });

    expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent(drafts[1]);
    expect(within(rail).getAllByRole("tab", { name: /^Side chat/ })).toHaveLength(drafts.length);
    expect(readSessionWorkspaceState("conv_ws")).toMatchObject({
      openSideChats: drafts,
      selectedSideChatId: drafts[1],
    });
  });

  it.each(["collapsing the panel", "visiting Files"])(
    "restores the last subagent after %s without creating tabs",
    async (action) => {
      writeSessionWorkspaceState("conv_ws", {
        openSubagentTabs: [SUBAGENT_TAB],
        selectedSideChatId: SUBAGENT_TAB,
      });
      const host = document.body.appendChild(document.createElement("div"));
      onTestFinished(() => host.remove());
      const { rerender, onHide, onRightRailTabChange } = renderWorkspace({
        rightRailTab: "sidechat",
        rootSessionId: "conv_ws",
        toolStripHost: host,
        queryClient: clientWithSubagent(),
      });
      const rail = screen.getByRole("complementary", { name: "Workspace" });
      const tabCount = within(rail).getAllByRole("tab").length;
      expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_child");

      if (action === "collapsing the panel") {
        fireEvent.click(within(host).getByRole("button", { name: "Agents" }));
        expect(onHide).toHaveBeenCalledOnce();
        rerender({ open: false });
      } else {
        fireEvent.click(within(host).getByRole("button", { name: "Files" }));
        rerender({ rightRailTab: "files" });
      }
      fireEvent.click(within(host).getByRole("button", { name: "Agents" }));
      rerender({ open: true, rightRailTab: onRightRailTabChange.mock.lastCall?.[0] });

      expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_child");
      expect(within(rail).getAllByRole("tab")).toHaveLength(tabCount);
      expect(readSessionWorkspaceState("conv_ws")).toMatchObject({
        openSubagentTabs: [SUBAGENT_TAB],
        selectedSideChatId: SUBAGENT_TAB,
      });

      await userEvent.click(within(host).getByRole("button", { name: "More tools" }));
      await userEvent.click(screen.getByRole("button", { name: "Open Agents" }));
      expect(onRightRailTabChange).toHaveBeenLastCalledWith("subagents");
      rerender({ rightRailTab: onRightRailTabChange.mock.lastCall?.[0] });
      expect(screen.getByTestId("subagents-stub")).toBeVisible();
      expect(screen.queryByTestId("side-chat-pane-stub")).toBeNull();
      expect(within(rail).getAllByRole("tab")).toHaveLength(tabCount);

      fireEvent.click(within(host).getByRole("button", { name: "Files" }));
      rerender({ rightRailTab: "files" });
      fireEvent.click(within(host).getByRole("button", { name: "Agents" }));
      expect(onRightRailTabChange).toHaveBeenLastCalledWith("subagents");
      rerender({ rightRailTab: "subagents" });
      expect(screen.queryByTestId("side-chat-pane-stub")).toBeNull();
      expect(within(rail).getAllByRole("tab")).toHaveLength(tabCount);
    },
  );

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
    const { rerender } = renderWorkspace({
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
    rerender({ toolStripHost: document.createElement("div") });
    const toolbar = within(rail).getByRole("toolbar", { name: "Workspace tabs" });
    expect(within(toolbar).getByRole("tab", { name: "Research agent" })).toBeVisible();
    expect(within(toolbar).getByRole("link", { name: "Open full screen" })).toHaveAttribute(
      "href",
      "/c/conv_child?debug=1&panel=agents",
    );
    expect(pane).not.toHaveTextContent("Research agent");
    expect(within(pane).queryByRole("link", { name: "Open full screen" })).toBeNull();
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

  it("still fills a pending native side chat when the rail remounts during the fork", async () => {
    const before = useChatStore.getState();
    const send = vi.fn(() => Promise.resolve());
    useChatStore.setState({
      sessionHarness: "codex-native",
      boundAgentId: "agent_x",
      send,
      sideChatComposers: { "pending:one": { text: "", files: [], starting: true } },
      awaitingSideChatDrafts: [],
    });
    try {
      writeSessionWorkspaceState("conv_ws", {
        openSideChats: ["pending:one"],
        selectedSideChatId: "pending:one",
      });
      const first = renderWorkspace({ rightRailTab: "sidechat" });
      fireEvent.click(screen.getByRole("button", { name: "Start side chat" }));
      await waitFor(() => expect(send).toHaveBeenCalled());
      first.view.unmount();
      renderWorkspace({ rightRailTab: "sidechat" });

      act(() => {
        useChatStore.setState({ sideChatToOpen: { childId: "conv_fork", parentId: "conv_ws" } });
      });

      const rail = screen.getByRole("complementary", { name: "Workspace" });
      expect(within(rail).queryByRole("tab", { name: "Side chat 2" })).not.toBeInTheDocument();
      expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_fork");
      // Its composer goes with it, so no tab is left showing Working.
      expect(useChatStore.getState().sideChatComposers["pending:one"]).toBeUndefined();
    } finally {
      useChatStore.setState({
        sessionHarness: before.sessionHarness,
        boundAgentId: before.boundAgentId,
        send: before.send,
        sideChatComposers: {},
        awaitingSideChatDrafts: [],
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

  it("closes an unpinned page tab, leaving the rail open once it was the last tab", () => {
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
    expect(onHide).not.toHaveBeenCalled();
  });

  it("hides the rail on Close from a fixed page", () => {
    writePinnedWorkspaceTabs(["files", "subagents"]);
    const { onHide } = renderWorkspace({ rightRailTab: "files" });
    focusRail();
    close();
    expect(onHide).toHaveBeenCalledTimes(1);
  });

  it("owns Close on the tool strip but passes it on from the composer or another browser view", () => {
    const host = document.body.appendChild(document.createElement("div"));
    onTestFinished(() => host.remove());
    const onClose = vi.fn();
    const { onCloseFile, onHide } = renderWorkspace({
      toolStripHost: host,
      openFiles: ["src/a.ts"],
      selectedFilePath: "src/a.ts",
    });
    // A lower-priority handler, as AppShell registers, receives what the rail declines.
    renderHook(() => useDesktopCommand("close", onClose));

    const files = within(host).getByRole("button", { name: "Files", pressed: true });
    act(() => files.focus());
    expect(files).toHaveFocus();
    close("browser-tab:another-session:tab");
    expect(onCloseFile).not.toHaveBeenCalled();
    expect(onHide).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledTimes(1);

    const originalUrl = window.location.href;
    onTestFinished(() => window.history.replaceState(null, "", originalUrl));
    window.history.replaceState(null, "", "/c/conv_ws");
    onClose.mockImplementation(() => window.history.replaceState(null, "", "/"));
    act(() => close());
    expect(onCloseFile).toHaveBeenCalledWith("src/a.ts");
    expect(window.location.pathname).toBe("/c/conv_ws");

    const composer = render(<textarea />).getByRole("textbox");
    act(() => composer.focus());
    expect(composer).toHaveFocus();
    act(() => close());
    expect(window.location.pathname).toBe("/");
    expect(onCloseFile).toHaveBeenCalledTimes(1);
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

  it("opens the Chrome browser tab for New Browser Tab when it is the default browser", () => {
    writeDefaultBrowser("chrome");
    offerChromeBrowserToLinks();
    try {
      const { onRightRailTabChange } = renderWorkspace({
        showBrowserTab: true,
        showChromeBrowser: true,
      });
      act(() => sendCommand({ command: "new-browser-tab", browserViewId: null }));
      expect(onRightRailTabChange).toHaveBeenCalledWith("chrome-browser");
      expect(onRightRailTabChange).not.toHaveBeenCalledWith("browser");
      // The first opens the Chrome browser on the host's own tabs.
      expect(takeChromeBrowserNewTabs("conv_ws")).toEqual([]);

      // Pressed again, it asks for a new tab, shown in the rail meanwhile.
      act(() => sendCommand({ command: "new-browser-tab", browserViewId: null }));
      expect(takeChromeBrowserNewTabs("conv_ws")).toEqual([{ requestId: expect.any(String) }]);
      expect(screen.getByRole("tab", { name: "New tab" })).toBeInTheDocument();
    } finally {
      cachedInfo.value = null;
      localStorage.clear();
    }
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

  describe("with Chrome tabs in the rail", () => {
    const TABS = [
      { id: "t1", title: "Docs", url: "https://example.com/docs" },
      { id: "t2", title: "Guide", url: "https://example.org/guide" },
    ];
    beforeEach(() => {
      vi.mocked(toast.error).mockClear();
      writeSessionWorkspaceState("conv_ws", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
    });
    afterEach(() => {
      cachedInfo.value = null;
      writeDefaultBrowser("system");
    });
    const closing = () => readSessionWorkspaceState("conv_ws").closingChromeBrowserTabs ?? [];

    describe("while Draw is open on the Chrome tab on screen", () => {
      const drawOn = () => act(() => openTool(chromeBrowserDesignTabId("conv_ws"), "draw"));
      afterEach(() => resetDesignTools());

      it("doesn't switch, close or open Chrome tabs from the rail, menus or commands", async () => {
        writeDefaultBrowser("chrome");
        offerChromeBrowserToLinks();
        renderWorkspace({ showChromeBrowser: true, rightRailTab: "chrome-browser" });
        drawOn();

        // Another Chrome tab can't be picked, and none can be closed.
        expect(screen.getByRole("tab", { name: "Guide" })).toBeDisabled();
        fireEvent.click(screen.getByRole("tab", { name: "Guide" }));
        expect(screen.getByRole("tab", { name: "Docs" })).toHaveAttribute("aria-selected", "true");
        expect(screen.getByRole("button", { name: "Close Docs" })).toBeDisabled();
        fireEvent.mouseUp(screen.getByRole("tab", { name: "Guide" }), { button: 1 });
        fireEvent(
          screen.getByRole("tab", { name: "Guide" }),
          new MouseEvent("auxclick", { bubbles: true, button: 1 }),
        );
        focusRail();
        act(() => close());
        act(() => sendCommand({ command: "next-tab", browserViewId: null }));
        act(() => sendCommand({ command: "new-browser-tab", browserViewId: null }));
        expect(closing()).toEqual([]);
        expect(chromePane.props?.pickedTabId ?? null).toBeNull();
        expect(takeChromeBrowserNewTabs("conv_ws")).toEqual([]);
        // Open new keeps the item, unusable for now.
        fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
        expect(await screen.findByRole("menuitem", { name: "Chrome browser" })).toHaveAttribute(
          "aria-disabled",
          "true",
        );
        fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });

        // Once Draw closes, the rail picks Chrome tabs again.
        act(() => closeTool(chromeBrowserDesignTabId("conv_ws")));
        fireEvent.click(screen.getByRole("tab", { name: "Guide" }));
        expect(chromePane.props?.pickedTabId).toBe("t2");
        expect(screen.getByRole("tab", { name: "Guide" })).toHaveAttribute("aria-selected", "true");
      });

      it("keeps a closed Chrome tab to reopen once Draw closes", () => {
        renderWorkspace({ showChromeBrowser: true, rightRailTab: "chrome-browser" });
        fireEvent.click(screen.getByRole("button", { name: "Close Guide" }));
        drawOn();

        act(() => sendCommand({ command: "reopen-closed-tab", browserViewId: null }));
        expect(takeChromeBrowserNewTabs("conv_ws")).toEqual([]);

        act(() => closeTool(chromeBrowserDesignTabId("conv_ws")));
        act(() => sendCommand({ command: "reopen-closed-tab", browserViewId: null }));
        expect(takeChromeBrowserNewTabs("conv_ws")).toEqual([
          { url: "https://example.org/guide", requestId: expect.any(String) },
        ]);
      });
    });

    it("closes the Chrome tab on screen for Close", () => {
      renderWorkspace({ showChromeBrowser: true, rightRailTab: "chrome-browser" });
      fireEvent.click(screen.getByRole("tab", { name: "Guide" }));
      focusRail();

      act(() => close());

      expect(closing()).toEqual(["t2"]);
      expect(screen.getByRole("tab", { name: "Docs" })).toHaveAttribute("aria-selected", "true");
    });

    it("steps between Chrome tabs and reopens a closed one at its page", () => {
      renderWorkspace({ showChromeBrowser: true, rightRailTab: "chrome-browser" });

      act(() => sendCommand({ command: "next-tab", browserViewId: null }));
      expect(chromePane.props?.pickedTabId).toBe("t2");
      expect(screen.getByRole("tab", { name: "Guide" })).toHaveAttribute("aria-selected", "true");
      act(() => sendCommand({ command: "previous-tab", browserViewId: null }));
      expect(chromePane.props?.pickedTabId).toBe("t1");
      expect(screen.getByRole("tab", { name: "Docs" })).toHaveAttribute("aria-selected", "true");
      act(() => sendCommand({ command: "next-tab", browserViewId: null }));

      fireEvent.click(screen.getByRole("button", { name: "Close Guide" }));
      act(() => sendCommand({ command: "reopen-closed-tab", browserViewId: null }));
      expect(takeChromeBrowserNewTabs("conv_ws")).toEqual([
        { url: "https://example.org/guide", requestId: expect.any(String) },
      ]);
      expect(screen.getByRole("tab", { name: "New tab" })).toBeInTheDocument();
    });

    it("finishes a reopen started before switching to another session and back", () => {
      writeSessionWorkspaceState("conv_switch", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: TABS,
      });
      const { rerender } = renderWorkspace({
        conversationId: "conv_switch",
        showChromeBrowser: true,
        rightRailTab: "chrome-browser",
      });
      fireEvent.click(screen.getByRole("button", { name: "Close Guide" }));
      act(() => sendCommand({ command: "reopen-closed-tab", browserViewId: null }));
      const asked = takeChromeBrowserNewTabs("conv_switch");
      expect(asked).toEqual([{ url: "https://example.org/guide", requestId: expect.any(String) }]);

      rerender({ conversationId: "conv_other" });
      rerender({ conversationId: "conv_switch" });
      // Still opening after the round trip, then settled by the host.
      expect(screen.getByRole("tab", { name: "New tab" })).toBeInTheDocument();
      const reopened = { id: "t9", title: "Guide", url: "https://example.org/guide" };
      // The pane sends it, and the host then says it opened it.
      act(() => chromePane.props?.onNewTabSent?.(asked[0].requestId));
      expect(screen.getByRole("tab", { name: "New tab" })).toBeInTheDocument();
      act(() =>
        chromePane.props?.onTabsChange?.({
          tabs: [TABS[0], reopened],
          shownTabId: "t9",
          tabControls: true,
          firstOfConnection: false,
          requests: { opened: { [asked[0].requestId]: "t9" }, failed: [] },
        }),
      );

      expect(screen.getByRole("tab", { name: "Guide" })).toHaveAttribute("aria-selected", "true");
      expect(toast.error).not.toHaveBeenCalled();
      // The history entry went with it.
      act(() => sendCommand({ command: "reopen-closed-tab", browserViewId: null }));
      expect(takeChromeBrowserNewTabs("conv_switch")).toEqual([]);
    });

    it("leaves nothing to reopen for a close the host refused", () => {
      // Its own session, so other tests' closed tabs stay out of its history.
      writeSessionWorkspaceState("conv_refused", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: TABS,
      });
      renderWorkspace({
        conversationId: "conv_refused",
        showChromeBrowser: true,
        rightRailTab: "chrome-browser",
      });
      fireEvent.click(screen.getByRole("button", { name: "Close Guide" }));
      act(() =>
        chromePane.props?.onTabsChange?.({
          tabs: TABS,
          shownTabId: "t1",
          tabControls: true,
          firstOfConnection: false,
          requests: { opened: {}, failed: [] },
          failed: { action: "close_tab", tabId: "t2" },
        }),
      );
      expect(screen.getByRole("tab", { name: "Guide" })).toBeInTheDocument();

      act(() => sendCommand({ command: "reopen-closed-tab", browserViewId: null }));

      expect(takeChromeBrowserNewTabs("conv_refused")).toEqual([]);
    });

    it("keeps a closed Chrome tab reopenable until the host opens it again", () => {
      // Its own session, so other tests' closed tabs stay out of its history.
      writeSessionWorkspaceState("conv_reopen", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: TABS,
      });
      renderWorkspace({
        conversationId: "conv_reopen",
        showChromeBrowser: true,
        rightRailTab: "chrome-browser",
      });
      fireEvent.click(screen.getByRole("button", { name: "Close Guide" }));
      const reopen = () =>
        act(() => sendCommand({ command: "reopen-closed-tab", browserViewId: null }));

      reopen();
      act(() => chromePane.props?.onNewTabsDropped?.());
      expect(toast.error).toHaveBeenCalledWith("Couldn't reopen the Chrome tab.");

      // Still in the history, so the next Reopen Closed Tab tries again, and succeeds.
      takeChromeBrowserNewTabs("conv_reopen");
      reopen();
      const asked = takeChromeBrowserNewTabs("conv_reopen");
      expect(asked).toEqual([{ url: "https://example.org/guide", requestId: expect.any(String) }]);
      const reopened = { id: "t9", title: "Guide", url: "https://example.org/guide" };
      // The pane sends it, and the host then says it opened it.
      act(() => chromePane.props?.onNewTabSent?.(asked[0].requestId));
      expect(screen.getByRole("tab", { name: "New tab" })).toBeInTheDocument();
      act(() =>
        chromePane.props?.onTabsChange?.({
          tabs: [TABS[0], reopened],
          shownTabId: "t9",
          tabControls: true,
          firstOfConnection: false,
          requests: { opened: { [asked[0].requestId]: "t9" }, failed: [] },
        }),
      );
      expect(screen.getByRole("tab", { name: "Guide" })).toHaveAttribute("aria-selected", "true");
      reopen();
      expect(takeChromeBrowserNewTabs("conv_reopen")).toEqual([]);
    });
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
