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
import userEvent from "@testing-library/user-event";
import { useMemo } from "react";
import { GitCompareIcon } from "lucide-react";
import { toast } from "sonner";

import { isPinnedTab } from "./pinnedTabs";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { browserViewId } from "@/lib/browserTabs";
import { resetDesktopCommandsForTests, useDesktopCommand } from "@/lib/desktopCommands";
import type * as UseTerminalsModule from "@/hooks/useTerminals";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type { PullRequest, PullRequestAssociation } from "@/hooks/usePullRequests";
import { pullRequestRecordKey, sessionRecordOwner } from "@/lib/pullRequestRecord";
import type * as PullRequestPageRouteModule from "@/pullRequestPage/pullRequestPageRoute";
import type { PullRequestPageRoute } from "@/pullRequestPage/pullRequestPageRoute";
import type * as PanesViewGateModule from "../panesViewGate";
import type * as UseTabsSidebarModule from "../useTabsSidebar";
import {
  appPaneTabActions,
  useAppPaneTitles,
  openTabAsPane,
  resetAppPanes,
  setAppPaneHidden,
  setAppPaneHost,
  usePendingAppPaneDrop,
} from "../appPanes";
import { paneDividerDrag } from "../paneDividerDrag";
import {
  PANE_SPLITS_KEY,
  readPaneSplit,
  resetPaneSplitsCache,
  updatePaneSplit,
} from "../paneSplitStore";
import type { PaneSizing } from "../paneSizing";
import { registerSplitSizing } from "../splitTargetActions";
import { mainSplitTarget } from "../terminalSplitTarget";
import { type TerminalLayout, terminalLayoutKeys } from "@/lib/terminalSplitLayout";
import { useChatStore } from "@/store/chatStore";
import { useFileFinderStore } from "@/store/fileFinder";
import type { TerminalGroup } from "@/lib/terminalGroups";
import {
  defaultWorkspaceTabs,
  PINNED_WORKSPACE_TABS_STORAGE_KEY,
  writeDefaultWorkspaceTab,
  writePinnedWorkspaceTabs,
} from "@/lib/workspaceTabPreferences";

import {
  beginClosingShells,
  resetTerminalGroupsCache,
  updateTerminalGroups,
} from "../terminalGroupsStore";
import { requestTerminalOpen, resetTerminalOpenRequestsForTests } from "../terminalOpenRequest";
import { resetTerminalPlacement, usePublishMainTerminalKeys } from "../terminalPlacement";
import { MOUNTED_SHELL_TAB_LIMIT } from "./shellTabBudget";
import { SWITCH_APP_LABEL } from "../workspaceCommands/model";
import { LEVEL_COMMENT, LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ } from "@/lib/permissionsApi";
import { terminalsQueryKey } from "@/lib/terminals";
import { readRecentWorkspaceFiles } from "@/lib/recentWorkspaceFiles";
import { LOCAL_RECONNECT_DESCRIPTION, LOCAL_RECONNECT_TITLE } from "@/shell/ReconnectSessionDialog";
import {
  isCommandAvailable,
  isCommandListed,
  type PaletteCommand,
  usePaletteCommands,
  usePaletteCommandsStore,
} from "@/store/paletteCommands";
import { usePullRequestListCounts } from "@/store/pullRequestListCounts";
import { useOwnsPaneCommands } from "@/store/PaletteCommandScope";
import { registeredPaletteCommands } from "@/test/paletteCommands";

import type { WorkspacePlaceViewProps } from "./placeViews/WorkspacePlaceView";
import { treeFileChosen } from "./placeViews/placeViewActions";
import type { RecentPullRequestFacts } from "./recentPullRequestRow";
import type * as UseTabStripWidth from "./useTabStripWidth";
import { SHELL_LIST_LIMIT_MS } from "./terminalTabConnection";
import { OWNER_RECONNECT_HINT, VIEWER_RESUME_HINT } from "./TerminalTabStatus";
import type * as UseRecentPullRequestFacts from "./useRecentPullRequestFacts";
import { resetSessionResumes } from "./useTerminalTabConnection";
import { WorkspaceTabsPanel, type WorkspaceTabsPanelProps } from "./WorkspaceTabsPanel";
import {
  openWorkspaceFile,
  openWorkspaceNewTab,
  resetWorkspaceTabsSessionsForTests,
  workspaceTabsSession,
} from "./workspaceTabsSessions";
import { MAX_WORKSPACE_TABS, saveWorkspaceTabsSession } from "./workspaceTabsPersistence";
import { placeIdentity, type WorkspacePlace } from "./workspacePlace";
import { WORKSPACE_HISTORY_LIMIT } from "./workspaceHistory";
import { resolveServerInfo } from "@/lib/capabilities";
import { isChromeBrowserDrawing } from "@/components/ChromeBrowserPane/chromeBrowserDrawing";
import type { ChromeBrowserTab } from "@/components/ChromeBrowserPane/chromeBrowserProtocol";
import { resetChromeBrowserTabsForTests } from "@/components/ChromeBrowserPane/useChromeBrowserTab";
import { resetDesignTools } from "@/components/BrowserPane/designTools/core/designToolsStore";
import { openLinkInChromeBrowser, takeChromeBrowserLink } from "@/lib/chromeBrowserLinks";
import { writeDefaultBrowser } from "@/lib/linkOpenPreferences";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { chromeFrame, FakeChromeWebSocket } from "@/test/fakeChromeWebSocket";

// The tabs' content has its own suites; these tests cover which panel owns the keyboard, and
// what the panel hands each place view.
const placeViews = vi.hoisted(() => ({
  latest: new Map<string, WorkspacePlaceViewProps>(),
  bySession: new Map<string, WorkspacePlaceViewProps>(),
  /** The views whose ⌘K command ran, by the key `latest` keeps them under. */
  ran: [] as string[],
  /** Whether each view owns its own keys now, such as a pull request's `/` and stack steps. */
  owns: new Map<string, boolean>(),
}));
vi.mock("./placeViews/WorkspacePlaceView", () => ({
  WorkspacePlaceView: (props: WorkspacePlaceViewProps) => {
    const place = props.place;
    const key = `${place.kind}:${"path" in place ? (place.path ?? "") : ""}`;
    placeViews.latest.set(key, props);
    placeViews.bySession.set(props.conversationId, props);
    placeViews.owns.set(key, useOwnsPaneCommands());
    // A Diffs view offers ⌘K a command under one source per session while it's on screen.
    const offers = place.kind === "changes" && props.active;
    const commands = useMemo(
      (): PaletteCommand[] =>
        offers
          ? [
              {
                id: "stub-diffs-command",
                label: "Stub Diffs Command",
                icon: GitCompareIcon,
                keywords: [],
                run: () => void placeViews.ran.push(key),
              },
            ]
          : [],
      [offers, key],
    );
    usePaletteCommands(`stub-diffs:${props.conversationId}`, "Diffs", commands);
    return <div data-testid="place-view-stub" />;
  },
}));
// The Search tab's results have their own suite; this one checks what choosing one opens.
const contentSearch = vi.hoisted(() => ({
  onFileSelect: undefined as
    ((path: string, options?: { line?: number; column?: number }) => void) | undefined,
}));
vi.mock("../ContentSearchPanel", () => ({
  ContentSearchPanel: (props: {
    onFileSelect: typeof contentSearch.onFileSelect;
    inputRef?: React.Ref<HTMLInputElement>;
  }) => {
    contentSearch.onFileSelect = props.onFileSelect;
    return <input aria-label="Search text in workspace" ref={props.inputRef} />;
  },
}));
// Off as these tests' server reports it, with no route to the new page; a test turns them on.
const pullRequestPage = vi.hoisted(() => ({
  v2: false,
  route: null as null | "loading" | PullRequestPageRoute,
}));
vi.mock("@/lib/workspaceSurfaces", () => ({ usePullRequestsV2: () => pullRequestPage.v2 }));
vi.mock("@/pullRequestPage/pullRequestPageRoute", async (importOriginal) => ({
  ...(await importOriginal<typeof PullRequestPageRouteModule>()),
  // As the real hook, a view with no session asks for no route.
  usePullRequestNewPage: (sessionId: string) =>
    pullRequestPage.route === "loading" ? "loading" : !!sessionId && pullRequestPage.route !== null,
}));
// Pull request facts a test knows already, as if the session had read them; null reads the cache.
const knownPullRequests = vi.hoisted(() => ({
  facts: null as null | RecentPullRequestFacts,
}));
vi.mock("./useRecentPullRequestFacts", async (importOriginal) => {
  const original = await importOriginal<typeof UseRecentPullRequestFacts>();
  return {
    useRecentPullRequestFacts: (conversationId: string, urls: readonly string[]) => {
      const real = original.useRecentPullRequestFacts(conversationId, urls);
      return knownPullRequests.facts ?? real;
    },
  };
});
vi.mock("@/components/BrowserPane/BrowserPane", () => ({
  BrowserPane: ({ active }: { active?: boolean }) => (
    <div data-testid="browser-pane-stub" data-active={String(active ?? true)} />
  ),
}));
vi.mock("@/hooks/useTerminals", async (importOriginal) => ({
  ...(await importOriginal<typeof UseTerminalsModule>()),
  useTerminals: vi.fn(() => ({ terminals: [], isLoading: false, error: null })),
}));

// Resume session asks the server to start the runner; the tests answer for it.
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  retrySession: vi.fn(async () => ({})),
}));
// A shell tab shows upstream's terminal view, whose connection has its own suite.
vi.mock("@/components/blocks/TerminalView", () => ({
  TerminalView: ({ terminalId }: { terminalId: string }) => (
    <div data-testid="terminal-view-stub" data-terminal={terminalId} />
  ),
}));

// A side chat's pane has its own suite; this stub only sends a draft's first message.
vi.mock("@/components/chat/SideChatPane", () => ({
  SideChatPane: ({
    childId,
    onStart,
  }: {
    childId: string;
    onStart?: (text: string) => Promise<void>;
  }) => (
    <div data-testid="side-chat-pane-stub">
      {childId}
      {childId.startsWith("pending:") && onStart && (
        <button type="button" onClick={() => void onStart("question")}>
          Start side chat
        </button>
      )}
    </div>
  ),
}));

// Whether the session's main area shows the panes view; off unless a case turns it on.
const panesGate = vi.hoisted(() => ({ shown: false }));
vi.mock("../panesViewGate", async (importOriginal) => ({
  ...(await importOriginal<typeof PanesViewGateModule>()),
  usePanesView: () => panesGate.shown,
  usePanesSplitsAllowed: (readOnly: boolean) => panesGate.shown && !readOnly,
}));

// `layout`: the tabs sidebar's wide strip; `wide`: the window is 48rem or wider.
const wideStrip = vi.hoisted(() => ({ wide: true, layout: true }));
vi.mock("../useTabsSidebar", async (importOriginal) => ({
  ...(await importOriginal<typeof UseTabsSidebarModule>()),
  useWideTabsSidebar: () => wideStrip.layout && wideStrip.wide,
}));

// How many strip entries the strip shares its width among, as the panel last said.
const stripWidthCounts = vi.hoisted(() => ({ latest: -1 }));
vi.mock("./useTabStripWidth", async (importOriginal) => {
  const actual = await importOriginal<typeof UseTabStripWidth>();
  return {
    ...actual,
    useTabStripWidth: (...args: Parameters<typeof actual.useTabStripWidth>) => {
      stripWidthCounts.latest = args[0];
      return actual.useTabStripWidth(...args);
    },
  };
});

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
// A shell that couldn't end is still running, so its toast stays until the person dismisses it.
const STAYS_UNTIL_DISMISSED = { duration: Number.POSITIVE_INFINITY, closeButton: true };

type PanelOverrides = Partial<WorkspaceTabsPanelProps> & { conversationId: string };

function panel(overrides: PanelOverrides) {
  return (
    <WorkspaceTabsPanel
      key={overrides.conversationId}
      width={360}
      handleProps={{ tabIndex: 0 }}
      showFilesPanel
      showGithubTab={false}
      showBrowserTab
      changedCount={0}
      changedFiles={[]}
      subagentsWorking={0}
      agentCount={0}
      rootSessionId={overrides.conversationId}
      terminalKeys={[]}
      openTerminalTab={vi.fn()}
      confirmCloseShell={vi.fn(async () => true)}
      confirmCloseShells={vi.fn(async () => true)}
      endShell={vi.fn(async () => true)}
      maximized={false}
      onToggleMaximized={vi.fn()}
      permissionLevel={3}
      filesPanelSort="alpha"
      onSortChange={vi.fn()}
      filesPanelShowHidden={false}
      onShowHiddenChange={vi.fn()}
      {...overrides}
    />
  );
}

function renderPanels(panels: readonly PanelOverrides[]) {
  const tree = (current: readonly PanelOverrides[]) => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <TooltipProvider delayDuration={0}>{current.map(panel)}</TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(tree(panels));
  return { rerender: (next: readonly PanelOverrides[]) => view.rerender(tree(next)) };
}

/** The sessions whose workspace rows ⌘K offers, by the id each row is namespaced under. */
function sessionsWithWorkspaceRows(): string[] {
  const ids = registeredPaletteCommands()
    .map((command) => /^workspace:([^:]+):/.exec(command.id)?.[1])
    .filter((id): id is string => id !== undefined);
  return [...new Set(ids)].sort();
}

function listedPaletteCommands() {
  return registeredPaletteCommands().filter((command) => isCommandListed(command.availability));
}

function browserTabCount(sessionId: string): number {
  return workspaceTabsSession(sessionId)
    .store.tabs()
    .filter((tab) => "place" in tab && tab.place.kind === "web").length;
}

/** Cmd+Alt+B on a Mac, the new-browser chord. */
function pressNewBrowser() {
  fireEvent.keyDown(window, { code: "KeyB", key: "b", metaKey: true, altKey: true });
}

/** Cmd+Alt+W, Close tab's chord where no desktop shell routes ⌘W. */
function pressCloseTab() {
  fireEvent.keyDown(window, { code: "KeyW", key: "w", metaKey: true, altKey: true });
}

beforeEach(() => {
  // These sessions start on an empty New tab; the Settings pins have their own tests.
  window.localStorage.setItem(PINNED_WORKSPACE_TABS_STORAGE_KEY, "[]");
  vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
  placeViews.latest.clear();
  placeViews.bySession.clear();
  placeViews.ran.length = 0;
  placeViews.owns.clear();
  wideStrip.wide = true;
  wideStrip.layout = true;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  resetWorkspaceTabsSessionsForTests();
  usePaletteCommandsStore.setState({ groups: {} });
  usePullRequestListCounts.setState({ counts: {} });
  queryClient.clear();
  resetSessionResumes();
  knownPullRequests.facts = null;
  pullRequestPage.v2 = false;
  pullRequestPage.route = null;
  panesGate.shown = false;
  resetPaneSplitsCache();
  resetTerminalPlacement();
  resetTerminalOpenRequestsForTests();
  resetTerminalGroupsCache();
  resetAppPanes();
  window.localStorage.clear();
});

describe("WorkspaceTabsPanel keyboard target", () => {
  it("offers the session view's rows and browser chord with no props, as before", async () => {
    renderPanels([{ conversationId: "conv_a" }]);
    await waitFor(() => expect(sessionsWithWorkspaceRows()).not.toEqual([]));
    expect(sessionsWithWorkspaceRows()).toEqual(["conv_a"]);
    const before = browserTabCount("conv_a");

    act(pressNewBrowser);

    await waitFor(() => expect(browserTabCount("conv_a")).toBe(before + 1));
  });

  it("lets only the keyboard target among contained panels answer ⌘K and the chords", async () => {
    const { rerender } = renderPanels([
      { conversationId: "conv_a", contained: true, keyboardTarget: true },
      { conversationId: "conv_b", contained: true, keyboardTarget: false },
    ]);
    await waitFor(() => expect(sessionsWithWorkspaceRows()).not.toEqual([]));
    expect(sessionsWithWorkspaceRows()).toEqual(["conv_a"]);
    const [a, b] = [browserTabCount("conv_a"), browserTabCount("conv_b")];

    act(pressNewBrowser);
    await waitFor(() => expect(browserTabCount("conv_a")).toBe(a + 1));
    expect(browserTabCount("conv_b")).toBe(b);

    // Selecting the other cell moves every row and chord with it.
    rerender([
      { conversationId: "conv_a", contained: true, keyboardTarget: false },
      { conversationId: "conv_b", contained: true, keyboardTarget: true },
    ]);
    expect(sessionsWithWorkspaceRows()).toEqual(["conv_b"]);

    act(pressNewBrowser);
    await waitFor(() => expect(browserTabCount("conv_b")).toBe(b + 1));
    expect(browserTabCount("conv_a")).toBe(a + 1);

    // Close tab closes the target's selected browser tab only.
    act(pressCloseTab);
    await waitFor(() => expect(browserTabCount("conv_b")).toBe(b));
    expect(browserTabCount("conv_a")).toBe(a + 1);
  });

  it("hands keyboard ownership to the target's place view only, while both show Files", async () => {
    renderPanels([
      { conversationId: "conv_a", contained: true, keyboardTarget: true },
      { conversationId: "conv_b", contained: true, keyboardTarget: false },
    ]);
    await act(async () => {
      for (const id of ["conv_a", "conv_b"]) {
        // oxlint-disable-next-line no-await-in-loop
        await workspaceTabsSession(id).store.open({ place: { kind: "files" } }, { opener: "user" });
      }
    });
    await waitFor(() => expect(placeViews.bySession.size).toBe(2));
    expect(placeViews.bySession.get("conv_a")).toMatchObject({
      active: true,
      keyboardTarget: true,
    });
    expect(placeViews.bySession.get("conv_b")).toMatchObject({
      active: true,
      keyboardTarget: false,
    });
  });

  it("offers one browser row in a contained target, its own chord's, and none elsewhere", async () => {
    renderPanels([
      { conversationId: "conv_a", contained: true, keyboardTarget: true },
      { conversationId: "conv_b", contained: true, keyboardTarget: false },
    ]);
    await waitFor(() => expect(sessionsWithWorkspaceRows()).not.toEqual([]));

    const browserRows = listedPaletteCommands().filter(
      (command) => command.label === "Open a new browser tab",
    );
    expect(browserRows).toHaveLength(1);
    expect(browserRows[0].nativeShortcut).toBeDefined();
  });
});

describe("the panel's placement", () => {
  const workspace = () => screen.getByRole("complementary", { name: "Workspace", hidden: true });

  it("docks in the rail by default, with its width, resize handle and full screen", () => {
    renderPanels([
      { conversationId: "conv_a", handleProps: { tabIndex: 0, "data-testid": "resize" } as never },
    ]);
    expect(workspace().className).toMatch(/(^| )hidden( |$)/);
    expect(workspace().style.width).toBe("360px");
    expect(screen.getByTestId("resize")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Full screen", hidden: true })).toBeInTheDocument();
  });

  // A closed rail is aria-hidden, which leaves its landmark out of the accessibility tree.
  const rail = () => document.querySelector<HTMLElement>('aside[aria-label="Workspace"]')!;

  it("names its open state data-rail-state, so a toggle doesn't restyle what's inside", () => {
    const view = renderPanels([{ conversationId: "conv_a", open: true }]);
    expect(rail()).toHaveAttribute("data-rail-state", "open");
    expect(rail()).not.toHaveAttribute("data-state");
    view.rerender([{ conversationId: "conv_a", open: false }]);
    expect(rail()).toHaveAttribute("data-rail-state", "closed");
  });

  it("moves focus out of a collapsing rail before it goes inert, and keeps it out", () => {
    const outside = document.createElement("button");
    document.body.append(outside);
    const view = renderPanels([{ conversationId: "conv_a", open: true, inert: false }]);
    const inside = screen.getByRole("button", { name: "Full screen", hidden: true });
    inside.focus();
    expect(inside).toHaveFocus();
    view.rerender([{ conversationId: "conv_a", open: false, inert: false }]);
    expect(rail()).not.toHaveAttribute("inert");
    expect(inside).not.toHaveFocus();
    // Focus that enters from outside goes back where it came from.
    outside.focus();
    inside.focus();
    expect(outside).toHaveFocus();
    outside.blur();
    outside.remove();
  });

  it("keeps focus out of an open rail while its host says it's about to go inert", () => {
    const view = renderPanels([{ conversationId: "conv_a", open: true, inertPending: true }]);
    const inside = screen.getByRole("button", { name: "Full screen", hidden: true });
    inside.focus();
    expect(inside).not.toHaveFocus();
    view.rerender([{ conversationId: "conv_a", open: true, inertPending: false }]);
    inside.focus();
    expect(inside).toHaveFocus();
  });

  it("fills a drawer at any width, with no resize handle or full screen", () => {
    renderPanels([
      {
        conversationId: "conv_a",
        placement: "drawer",
        handleProps: { tabIndex: 0, "data-testid": "resize" } as never,
      },
    ]);
    // Shown below the desktop breakpoint too, and as wide as the drawer.
    expect(workspace().className).not.toMatch(/(^| )hidden( |$)/);
    expect(workspace().className).toMatch(/(^| )flex( |$)/);
    expect(workspace().style.width).toBe("");
    expect(screen.queryByTestId("resize")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Full screen", hidden: true }),
    ).not.toBeInTheDocument();
  });
});

function toolHost() {
  const host = document.createElement("div");
  document.body.append(host);
  onTestFinished(() => host.remove());
  return host;
}

describe("WorkspaceTabsPanel session tools", () => {
  it.each(["exited", "closing", "split-closing"])(
    "restores a live shell instead of the %s resource",
    async (state) => {
      const useTerminalsMock = vi.spyOn(await import("@/hooks/useTerminals"), "useTerminals");
      localStorage.setItem(
        "omnigent:session-tool-strip",
        JSON.stringify({ pinned: ["files", "shell"], order: [] }),
      );
      const conversationId = "conv_tools_shell_restore";
      const shellA = { id: "term_a", name: "a", session: "s1", running: true };
      const shellB = { id: "term_b", name: "b", session: "s1", running: true };
      const { store } = workspaceTabsSession(conversationId);
      await store.open(
        { place: { kind: "terminal", key: "terminal:term_b" } },
        { opener: "user", disposition: "new" },
      );
      await store.open(
        { place: { kind: "terminal", key: "terminal:term_a" } },
        { opener: "user", disposition: "new" },
      );
      const rememberedTabId = store.selectedTabId()!;
      useTerminalsMock.mockReturnValue({
        terminals: [shellA, shellB],
        isLoading: false,
        error: null,
      } as ReturnType<typeof UseTerminalsModule.useTerminals>);
      const props = {
        conversationId,
        toolStripHost: toolHost(),
        terminalKeys: ["terminal:term_a", "terminal:term_b"],
      };
      const view = renderPanels([props]);
      const strip = within(props.toolStripHost);
      await userEvent.click(strip.getByRole("button", { name: "Files" }));
      useTerminalsMock.mockReturnValue({
        terminals: [{ ...shellA, running: state !== "exited" }, shellB],
        isLoading: false,
        error: null,
      } as ReturnType<typeof UseTerminalsModule.useTerminals>);
      if (state === "split-closing") {
        const release = beginClosingShells(conversationId, ["terminal:term_a"]);
        onTestFinished(() => release?.());
      }
      view.rerender([
        { ...props, closingTerminalKeys: state === "closing" ? ["terminal:term_a"] : [] },
      ]);

      await userEvent.click(strip.getByRole("button", { name: "Shell" }));

      expect(store.selectedTab()?.binding).toEqual({ kind: "terminal", key: "terminal:term_b" });
      expect(store.findTab(rememberedTabId)).toBeDefined();
      if (state === "exited") {
        await userEvent.click(screen.getByRole("tab", { name: /a · s1$/ }));
        expect(store.selectedTabId()).toBe(rememberedTabId);
        useTerminalsMock.mockReturnValue({
          terminals: [
            { ...shellA, running: false },
            { ...shellB, running: false },
          ],
          isLoading: false,
          error: null,
        } as ReturnType<typeof UseTerminalsModule.useTerminals>);
        view.rerender([props]);
        await userEvent.click(strip.getByRole("button", { name: "Files" }));
        await userEvent.click(strip.getByRole("button", { name: "Shell" }));
        expect(store.selectedTab()?.place).toEqual({ kind: "new", app: "terminal" });
        expect(store.findTab(rememberedTabId)).toBeDefined();

        // Returning to Shell shows the unsubmitted chooser again instead of opening another.
        const chooserTabId = store.selectedTabId();
        const tabCount = store.tabs().length;
        await userEvent.click(strip.getByRole("button", { name: "Files" }));
        await userEvent.click(strip.getByRole("button", { name: "Shell" }));
        expect(store.selectedTabId()).toBe(chooserTabId);
        expect(store.tabs()).toHaveLength(tabCount);
      }
    },
  );

  it.each(["menu", "shortcut"])(
    "moves filtered resource tabs through the %s while keeping other tools in place",
    async (action) => {
      const conversationId = "conv_tools_move";
      const { store } = workspaceTabsSession(conversationId);
      // Another tool's pinned tab, which the Files strip doesn't show, mustn't block its moves.
      await store.open(
        { place: { kind: "terminal", key: "terminal:term_b" } },
        { opener: "user", disposition: "new" },
      );
      await store.open(
        { place: { kind: "files", path: "a.ts" } },
        { opener: "user", disposition: "new" },
      );
      await store.open(
        { place: { kind: "terminal", key: "terminal:term_a" } },
        { opener: "user", disposition: "new" },
      );
      await store.open(
        { place: { kind: "files", path: "b.ts" } },
        { opener: "user", disposition: "new" },
      );
      const [pinnedShell, fileA, shell, fileB] = store.tabs().map((tab) => tab.id);
      store.setPinned([pinnedShell], true);
      const host = toolHost();
      renderPanels([
        {
          conversationId,
          toolStripHost: host,
          terminalKeys: ["terminal:term_a", "terminal:term_b"],
        },
      ]);
      const toolbar = within(screen.getByRole("toolbar", { name: "Workspace tabs" }));
      const displayedOrder = () => toolbar.getAllByRole("tab").map((tab) => tab.textContent);
      expect(within(host).getByRole("button", { name: "Files" })).toHaveAttribute(
        "aria-pressed",
        "true",
      );
      expect(displayedOrder()).toEqual(["a.ts", "b.ts"]);

      for (const direction of ["left", "right"] as const) {
        const resourceTab = toolbar.getByRole("tab", { name: "b.ts" });
        if (action === "menu") {
          fireEvent.contextMenu(resourceTab.closest("[data-tab-strip-entry]")!);
          // oxlint-disable-next-line no-await-in-loop -- each move follows the previous one
          const move = await screen.findByRole("menuitem", { name: `Move ${direction}` });
          expect(move).not.toHaveAttribute("data-disabled");
          fireEvent.click(move);
        } else {
          fireEvent.keyDown(resourceTab, {
            key: direction === "left" ? "ArrowLeft" : "ArrowRight",
            altKey: true,
            shiftKey: true,
          });
        }
        expect(displayedOrder()).toEqual(
          direction === "left" ? ["b.ts", "a.ts"] : ["a.ts", "b.ts"],
        );
        expect(store.tabs().map((tab) => tab.id)).toEqual(
          direction === "left"
            ? [pinnedShell, fileB, shell, fileA]
            : [pinnedShell, fileA, shell, fileB],
        );
        expect(isPinnedTab(store.findTab(pinnedShell)!)).toBe(true);
      }
    },
  );

  it("shows a pinned resource tab as pinned, and its neighbor can't move past it", async () => {
    const conversationId = "conv_tools_pin";
    const { store } = workspaceTabsSession(conversationId);
    for (const path of ["a.ts", "b.ts"]) {
      // oxlint-disable-next-line no-await-in-loop -- each tab opens after the one before
      await store.open({ place: { kind: "files", path } }, { opener: "user", disposition: "new" });
    }
    renderPanels([{ conversationId, toolStripHost: toolHost() }]);
    const toolbar = within(screen.getByRole("toolbar", { name: "Workspace tabs" }));
    const entryOf = (name: string) =>
      toolbar.getByRole("tab", { name }).closest<HTMLElement>("[data-tab-strip-entry]")!;

    fireEvent.contextMenu(entryOf("a.ts"));
    fireEvent.click(await screen.findByRole("menuitem", { name: /^Pin tab/ }));

    await waitFor(() => expect(entryOf("a.ts")).toHaveAttribute("data-tab-pinned"));
    expect(entryOf("b.ts")).not.toHaveAttribute("data-tab-pinned");
    fireEvent.contextMenu(entryOf("b.ts"));
    expect(await screen.findByRole("menuitem", { name: "Move left" })).toHaveAttribute(
      "data-disabled",
    );
  });

  it.each([
    {
      label: "Files",
      places: [
        { kind: "files", path: "first.ts" },
        { kind: "files", path: "selected.ts" },
      ],
    },
    {
      label: "Pull Requests",
      places: [
        { kind: "pull", url: "https://example.com/project/pull/1", view: "summary" },
        { kind: "pull", url: "https://example.com/project/pull/2", view: "changes" },
      ],
    },
    {
      label: "Shell",
      places: [
        { kind: "terminal", key: "terminal:term_a" },
        { kind: "terminal", key: "terminal:term_b" },
      ],
    },
  ] as const)(
    "returns to the selected $label resource without replacing its tab",
    async ({ label, places }) => {
      const conversationId = "conv_tools_reuse";
      if (label === "Shell") {
        vi.spyOn(await import("@/hooks/useTerminals"), "useTerminals").mockReturnValue({
          terminals: [
            { id: "term_a", name: "a", session: "s1", running: true },
            { id: "term_b", name: "b", session: "s1", running: true },
          ],
          isLoading: false,
          error: null,
        } as ReturnType<typeof UseTerminalsModule.useTerminals>);
      }
      window.localStorage.setItem(
        "omnigent:session-tool-strip",
        JSON.stringify({ pinned: ["files", "github", "shell", "changes"], order: [] }),
      );
      const { store } = workspaceTabsSession(conversationId);
      await store.open({ place: places[0] }, { opener: "user", disposition: "new" });
      const result = await store.open({ place: places[1] }, { opener: "user", disposition: "new" });
      if (!result.ok) throw new Error(`Could not open the second ${places[1].kind} tab`);
      const { tabId } = result;
      const host = toolHost();
      renderPanels([
        {
          conversationId,
          toolStripHost: host,
          showGithubTab: true,
          terminalKeys: ["terminal:term_a", "terminal:term_b"],
        },
      ]);
      const strip = within(host);
      const resource = store.findTab(tabId);
      await userEvent.click(strip.getByRole("button", { name: "Diffs" }));
      await waitFor(() => expect(store.selectedTab()?.place.kind).toBe("changes"));
      const tabCount = store.tabs().length;
      expect(document.querySelector("aside [data-workspace-tab-id]")).toHaveAttribute(
        "data-workspace-tab-index",
        String(store.tabs().findIndex((tab) => tab.id === store.selectedTabId())),
      );

      await userEvent.click(strip.getByRole("button", { name: label }));

      expect(store.selectedTabId()).toBe(tabId);
      expect(store.findTab(tabId)).toEqual(resource);
      expect(store.tabs()).toHaveLength(tabCount);
      expect(strip.getByRole("button", { name: label })).toHaveAttribute("aria-pressed", "true");
      // Other tools stay reachable through the rail; this row holds only this tool's tabs.
      expect(document.querySelectorAll("aside [data-workspace-tab-id]")).toHaveLength(2);

      await userEvent.click(strip.getByRole("button", { name: "Diffs" }));
      await act(async () => {
        await Promise.all(
          Array.from({ length: WORKSPACE_HISTORY_LIMIT + 1 }, (_, step) =>
            store.open(
              { place: { kind: "changes", path: `other-${step}.ts` } },
              { opener: "user" },
            ),
          ),
        );
      });
      expect(store.history.state.visits).toHaveLength(WORKSPACE_HISTORY_LIMIT);
      expect(store.history.state.visits.some((visit) => visit.tabId === tabId)).toBe(false);

      await userEvent.click(strip.getByRole("button", { name: label }));

      expect(store.selectedTabId()).toBe(tabId);
      expect(store.findTab(tabId)).toEqual(resource);
      expect(store.tabs()).toHaveLength(tabCount);
    },
  );

  it("keeps the tool strip outside a collapsed inert panel and retains the header controls", async () => {
    const conversationId = "conv_tools_collapsed";
    const { store } = workspaceTabsSession(conversationId);
    await store.open({ place: { kind: "files" } }, { opener: "user" });
    const host = toolHost();
    const props = {
      conversationId,
      toolStripHost: host,
      onReveal: () => view.rerender([{ ...props, open: true, inert: false }]),
      onHide: () => view.rerender([{ ...props, open: false, inert: true }]),
    };
    const view = renderPanels([{ ...props, open: false, inert: true }]);
    const tools = within(host).getByRole("toolbar", { name: "Session tools" });
    expect(tools.closest("aside")).toBeNull();
    const files = within(host).getByRole("button", { name: "Files" });
    expect(files).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(files);
    expect(files).toHaveAttribute("aria-pressed", "true");
    const workspacePanel = within(screen.getByRole("complementary", { name: "Workspace" }));
    expect(workspacePanel.getByRole("button", { name: "Full screen" })).toBeInTheDocument();
    await userEvent.click(workspacePanel.getByRole("button", { name: "Close right panel" }));
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    expect(files).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(files);
    await userEvent.click(files);
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    expect(files).toHaveAttribute("aria-pressed", "false");
  });

  it.each([false, true])(
    "opens tab search from the palette with the wide strip set to %s",
    async (wide) => {
      wideStrip.wide = wide;
      const conversationId = "conv_tool_header";
      const { store } = workspaceTabsSession(conversationId);
      await store.open({ place: { kind: "files" } }, { opener: "user" });
      renderPanels([{ conversationId, toolStripHost: toolHost(), onHide: () => {} }]);
      const toolbar = screen.getByRole("toolbar", { name: "Workspace tabs" });
      const bar = within(toolbar);
      expect(toolbar).toHaveClass("h-12");
      expect(bar.getAllByText("Files")).toHaveLength(1);
      expect(bar.queryByRole("button", { name: "New tab" })).toBeNull();
      expect(bar.queryByRole("button", { name: "All tabs" })).toBeNull();
      const close = bar.getByRole("button", { name: "Close right panel" });
      expect(close.querySelector(".lucide-x")).toBeTruthy();
      // The header has no toggle under the tool strip, so the X stays in a narrow rail.
      expect(close.className).not.toContain("@max-[240px]/rail:hidden");
      expect(bar.getAllByRole("button").slice(-2)).toEqual([
        bar.getByRole("button", { name: "Full screen" }),
        close,
      ]);
      expect(toolbar.querySelector("[data-workspace-panel-header-actions]")).toBeInTheDocument();

      await act(async () => {
        await store.open(
          { place: { kind: "files", path: "notes.md" } },
          { opener: "user", disposition: "new" },
        );
      });
      expect(bar.getByRole("heading", { name: "Files" })).toBeVisible();
      expect(bar.getByRole("tab", { name: "notes.md", selected: true })).toBeVisible();

      const search = listedPaletteCommands().find((command) =>
        command.id.endsWith(":tab-action:search-tabs"),
      );
      expect(search).toBeDefined();
      act(() => search!.run());
      expect(await screen.findByRole("combobox", { name: "Search tabs" })).toHaveFocus();
      await userEvent.keyboard("{Escape}");
      await waitFor(() => expect(toolbar).toHaveFocus());
    },
  );
});

describe("the strip's Close right panel button", () => {
  const close = () => screen.getByRole("button", { name: "Close right panel", hidden: true });

  // The header's toggle beside Share collapses the panel; the corner holds a distinct X.
  it("closes the sidebar from an X after Full screen, not a Collapse", () => {
    const onHide = vi.fn();
    renderPanels([{ conversationId: "conv_a", open: true, onHide }]);
    expect(close().querySelector(".lucide-x")).not.toBeNull();
    // Without the tool strip, a narrow rail leaves the X's room to "+".
    expect(close().className).toContain("@max-[240px]/rail:hidden");
    expect(
      screen.queryByRole("button", { name: "Collapse right panel", hidden: true }),
    ).not.toBeInTheDocument();
    // The X's tooltip wrapper sits in the strip's trailing controls, which end Full screen, X.
    const controls = within(close().parentElement!.parentElement!).getAllByRole("button", {
      hidden: true,
    });
    expect(controls.slice(-2)).toEqual([
      screen.getByRole("button", { name: "Full screen", hidden: true }),
      close(),
    ]);
    fireEvent.click(close());
    expect(onHide).toHaveBeenCalledTimes(1);
  });
});

describe("the New tab's Search text", () => {
  afterEach(() => {
    useFileFinderStore.setState({ availableSessionId: null, textSearchAvailable: false });
  });

  it("shows only where the session's files can be searched for text, not just found", async () => {
    useFileFinderStore.setState({ availableSessionId: "s-files", textSearchAvailable: false });
    renderPanels([{ conversationId: "s-files" }]);
    act(() => void openWorkspaceNewTab("s-files"));
    await screen.findByTestId("workspace-new-tab-page");
    expect(screen.queryByRole("option", { name: /^Search text/ })).toBeNull();

    act(() => useFileFinderStore.setState({ textSearchAvailable: true }));
    expect(await screen.findByRole("option", { name: /^Search text/ })).toBeInTheDocument();
  });
});

describe("All tabs' place in the strip", () => {
  const button = (name: string) => screen.getByRole("button", { name, hidden: true });
  const precedes = (first: Element, second: Element) =>
    Boolean(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING);
  const firstTab = () => screen.getAllByRole("tab", { hidden: true })[0]!;
  const stripDividers = () =>
    document.querySelectorAll('aside[aria-label="Workspace"] [data-slot="separator"]');

  it("leads the strip as layers before the tabs, with the divider after New tab", () => {
    wideStrip.layout = false;
    renderPanels([{ conversationId: "conv_a", open: true }]);
    const allTabs = button("All tabs");
    expect(precedes(allTabs, firstTab())).toBe(true);
    expect(allTabs.querySelector(".lucide-layers")).not.toBeNull();
    expect(stripDividers()).toHaveLength(1);
    expect(precedes(button("New tab"), stripDividers()[0]!)).toBe(true);
    expect(precedes(stripDividers()[0]!, button("Full screen"))).toBe(true);
  });

  it("opens from a chevron beside Full screen, after the divider", () => {
    renderPanels([{ conversationId: "conv_a", open: true }]);
    const allTabs = button("All tabs");
    expect(precedes(firstTab(), allTabs)).toBe(true);
    expect(precedes(button("New tab"), allTabs)).toBe(true);
    expect(precedes(allTabs, button("Full screen"))).toBe(true);
    expect(allTabs.querySelector(".lucide-chevron-down")).not.toBeNull();
    // One divider, between New tab and All tabs.
    expect(stripDividers()).toHaveLength(1);
    expect(precedes(button("New tab"), stripDividers()[0]!)).toBe(true);
    expect(precedes(stripDividers()[0]!, allTabs)).toBe(true);
  });

  it("keeps the classic place in a grid cell", () => {
    renderPanels([{ conversationId: "conv_a", open: true, contained: true }]);
    const allTabs = button("All tabs");
    expect(precedes(allTabs, firstTab())).toBe(true);
    expect(allTabs.querySelector(".lucide-layers")).not.toBeNull();
    expect(precedes(button("New tab"), stripDividers()[0]!)).toBe(true);
  });

  // The drawer holds the tabs below the desktop breakpoint, past 48rem too.
  it.each([
    ["a narrow window's", false],
    ["a wider window's", true],
  ])("in %s drawer, stays before the tabs as layers with the flag on", async (_, wide) => {
    wideStrip.wide = wide;
    renderPanels([{ conversationId: "conv_a", open: true, placement: "drawer" }]);
    const allTabs = button("All tabs");
    expect(precedes(allTabs, firstTab())).toBe(true);
    expect(allTabs.querySelector(".lucide-layers")).not.toBeNull();
    expect(allTabs.querySelector(".lucide-chevron-down")).toBeNull();
    expect(stripDividers()).toHaveLength(1);
    expect(precedes(button("New tab"), stripDividers()[0]!)).toBe(true);
    await userEvent.click(allTabs);
    expect(await screen.findByRole("dialog", { hidden: true })).toHaveAttribute(
      "data-align",
      "start",
    );
  });

  it("lines its list up with the button's end", async () => {
    renderPanels([{ conversationId: "conv_a", open: true }]);
    await userEvent.click(button("All tabs"));
    const list = await screen.findByRole("dialog", { hidden: true });
    expect(list).toHaveAttribute("data-align", "end");
  });
});

describe("the Tasks tab's offer", () => {
  it.each([
    [true, "lists Open the Tasks panel among the workspace's commands"],
    [false, "leaves it out when the session has no workflows"],
  ])("%s: %s", async (showTasksTab) => {
    renderPanels([{ conversationId: "s-tasks", showTasksTab }]);
    await waitFor(() => expect(sessionsWithWorkspaceRows()).not.toEqual([]));
    const labels = listedPaletteCommands().map((command) => command.label);
    expect(labels.includes("Open the Tasks panel")).toBe(showTasksTab);
  });
});

describe("the Pull requests tab's count pill", () => {
  it("shows how many pull requests its list shows, as that changes, and none on one PR's tab", async () => {
    renderPanels([{ conversationId: "s-pulls", showGithubTab: true }]);
    const session = workspaceTabsSession("s-pulls");
    await act(async () => {
      await session.store.open({ place: { kind: "pulls" } }, { opener: "user" });
      await session.store.open(
        { place: { kind: "pull", url: "https://github.com/acme/app/pull/1", view: "summary" } },
        { opener: "user" },
      );
    });
    const pullsTab = () => screen.getByRole("tab", { name: /^Pull requests/ });
    const pullTab = () => screen.getByRole("tab", { name: /#1/ });
    // Until the list shows its rows, there's nothing to count.
    expect(pullsTab()).toHaveTextContent(/^Pull requests$/);
    const pullTitle = pullTab().textContent;

    act(() => usePullRequestListCounts.getState().publish("s-pulls", 4));
    expect(pullsTab()).toHaveTextContent(/^Pull requests4$/);
    act(() => usePullRequestListCounts.getState().publish("s-pulls", 3));
    expect(pullsTab()).toHaveTextContent(/^Pull requests3$/);
    expect(pullTab().textContent).toBe(pullTitle);

    // Another session's list doesn't count here, and an empty list shows no pill.
    act(() => usePullRequestListCounts.getState().publish("s-other", 9));
    expect(pullsTab()).toHaveTextContent(/^Pull requests3$/);
    act(() => usePullRequestListCounts.getState().publish("s-pulls", 0));
    expect(pullsTab()).toHaveTextContent(/^Pull requests$/);
  });
});

describe("a pull request chosen in the Pull requests tab", () => {
  it("becomes the tab's place: its title, its saved tabs and a step Back returns from", async () => {
    renderPanels([{ conversationId: "s-chosen-pr", showGithubTab: true }]);
    const session = workspaceTabsSession("s-chosen-pr");
    await act(async () => {
      await session.store.open({ place: { kind: "pulls" } }, { opener: "user" });
    });
    const tabId = session.store.selectedTabId()!;
    const url = "https://github.com/acme/app/pull/1";
    await act(async () => {
      placeViews.latest
        .get("pulls:")!
        .onNavigate({ kind: "pull", url, view: "summary" }, { replace: false });
    });
    expect(session.store.findTab(tabId)?.place).toEqual({ kind: "pull", url, view: "summary" });
    expect(screen.getByRole("tab", { name: /#1/ })).toBeInTheDocument();
    expect(window.localStorage.getItem("omnigent:workspace-tabs")).toContain(url);
    await act(async () => {
      await session.store.go("back");
    });
    expect(session.store.findTab(tabId)?.place).toEqual({ kind: "pulls" });
    expect(screen.getByRole("tab", { name: /^Pull requests/ })).toBeInTheDocument();
  });
});

describe("a changed file's own Diffs tab", () => {
  const changed = (path: string) => ({
    path,
    name: path.split("/").at(-1)!,
    status: "modified" as const,
    bytes: null,
    modified_at: null,
    lines_added: 1,
    lines_removed: 0,
  });
  // Listed out of order: the tab counts its place as the review orders the files.
  const changedFiles = [changed("b/main.go"), changed("c.go"), changed("a.go")];

  it("names the file with its place among the changes, also after a reload", async () => {
    renderPanels([{ conversationId: "s-file-tab", changedCount: 3, changedFiles }]);
    const session = workspaceTabsSession("s-file-tab");
    await act(async () => {
      await session.store.open({ place: { kind: "changes" } }, { opener: "user" });
      await session.store.open(
        { place: { kind: "changes", path: "b/main.go", fileTab: true } },
        { opener: "user", keepSelection: true },
      );
    });
    const expectTitles = () => {
      expect(screen.getByRole("tab", { name: /^Diffs/ })).toHaveTextContent(/^Diffs3$/);
      expect(screen.getByRole("tab", { name: /^main\.go/ })).toHaveTextContent(/^main\.go2\/3$/);
    };
    expectTitles();

    cleanup();
    resetWorkspaceTabsSessionsForTests();
    renderPanels([{ conversationId: "s-file-tab", changedCount: 3, changedFiles }]);
    expectTitles();
  });
});

describe("WorkspaceTabsPanel diff links", () => {
  it("opens a review's comment selection in the file tab, at its lines", async () => {
    const sessionId = "s-review-comment";
    renderPanels([{ conversationId: sessionId }]);
    const session = workspaceTabsSession(sessionId);
    await act(async () => {
      await session.store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    const request = {
      id: "selection-1",
      path: "src/app.ts",
      start_index: 0,
      end_index: 4,
      anchor_content: "code",
      text: "code",
    };
    await waitFor(() => expect(placeViews.latest.get("changes:")?.onCommentOnFile).toBeDefined());
    await act(async () => placeViews.latest.get("changes:")!.onCommentOnFile!(request));
    await waitFor(() =>
      expect(placeViews.latest.get("files:src/app.ts")?.commentSelection).toBe(request),
    );
    expect(placeViews.latest.get("files:src/app.ts")?.position).toEqual({ line: 1 });
  });

  it("hands a commenter's review comment to the file tab as well", async () => {
    const sessionId = "s-review-comment-commenter";
    renderPanels([{ conversationId: sessionId, permissionLevel: LEVEL_COMMENT }]);
    await act(async () => {
      await workspaceTabsSession(sessionId).store.open(
        { place: { kind: "changes" } },
        { opener: "user" },
      );
    });
    const request = {
      id: "selection-commenter",
      path: "src/app.ts",
      start_index: 0,
      end_index: 4,
      anchor_content: "code",
      text: "code",
    };
    await waitFor(() => expect(placeViews.latest.get("changes:")?.onCommentOnFile).toBeDefined());
    await act(async () => placeViews.latest.get("changes:")!.onCommentOnFile!(request));
    await waitFor(() =>
      expect(placeViews.latest.get("files:src/app.ts")?.commentSelection).toBe(request),
    );
  });

  it("does not offer review comments to a read-only viewer", async () => {
    const sessionId = "s-review-comment-read-only";
    renderPanels([{ conversationId: sessionId, permissionLevel: LEVEL_READ }]);
    await act(async () => {
      await workspaceTabsSession(sessionId).store.open(
        { place: { kind: "changes" } },
        { opener: "user" },
      );
    });
    await waitFor(() => expect(placeViews.latest.get("changes:")).toBeDefined());
    expect(placeViews.latest.get("changes:")?.onCommentOnFile).toBeUndefined();
  });

  it("opens a diff link's cited lines in the review, replacing an earlier citation", async () => {
    const sessionId = "s-diff-link";
    renderPanels([{ conversationId: sessionId }]);
    const session = workspaceTabsSession(sessionId);
    await act(async () => {
      await openWorkspaceFile(sessionId, "server/long.py", { line: 3, view: "diff" }, "user");
    });
    await act(async () => {
      await openWorkspaceFile(
        sessionId,
        "server/long.py",
        { line: 150, endLine: 151, column: 9, view: "diff" },
        "user",
      );
    });
    await waitFor(() =>
      expect(placeViews.latest.get("changes:server/long.py")?.position).toEqual({
        line: 150,
        endLine: 151,
        column: 9,
      }),
    );
    expect(placeViews.latest.get("files:server/long.py")).toBeUndefined();
    expect(
      session.store.tabs().filter((tab) => "place" in tab && tab.place.kind === "changes"),
    ).toHaveLength(1);
  });
});

describe("WorkspaceTabsPanel search results", () => {
  it("opens a chosen match's file at its line", async () => {
    renderPanels([{ conversationId: "s-search-line", showContentSearch: true }]);
    const { store } = workspaceTabsSession("s-search-line");
    await act(async () => {
      await store.open({ place: { kind: "search" } }, { opener: "user" });
    });
    await waitFor(() => expect(contentSearch.onFileSelect).toBeDefined());
    await act(async () => {
      contentSearch.onFileSelect?.("src/app.py", { line: 351, column: 3 });
    });
    await waitFor(() =>
      expect(
        store
          .tabs()
          .flatMap((tab) => ("place" in tab && tab.place.kind === "files" ? [tab.place] : [])),
      ).toContainEqual({ kind: "files", path: "src/app.py", line: { start: 351, column: 3 } }),
    );
  });
});

describe("WorkspaceTabsPanel and the Workspace settings", () => {
  it("starts a new session on its pinned pages and follows a changed first page", async () => {
    writePinnedWorkspaceTabs(["files", "subagents", "tasks"]);
    writeDefaultWorkspaceTab("subagents");
    // Tasks isn't offered in this session, so it isn't pinned there.
    renderPanels([{ conversationId: "s-settings", showTasksTab: false }]);
    const { store } = workspaceTabsSession("s-settings");
    const strip = () =>
      store.tabs().map((tab) => ("place" in tab ? [tab.place.kind, tab.pinned === true] : null));
    await waitFor(() =>
      expect(strip()).toEqual([
        ["files", true],
        ["agents", true],
      ]),
    );
    expect(store.selectedTab()?.place.kind).toBe("agents");
    act(() => writeDefaultWorkspaceTab("files"));
    await waitFor(() => expect(store.selectedTab()?.place.kind).toBe("files"));
  });

  it("pins no pages in a new session with Settings as shipped", async () => {
    window.localStorage.removeItem(PINNED_WORKSPACE_TABS_STORAGE_KEY);
    renderPanels([{ conversationId: "s-settings-shipped" }]);
    const { store } = workspaceTabsSession("s-settings-shipped");
    await waitFor(() => expect(store.selectedTab()?.place.kind).toBe("new"));
    await act(async () => {});
    expect(store.tabs().map((tab) => ("place" in tab ? tab.place.kind : null))).toEqual(["new"]);
  });

  it("keeps a file a link opened before the sidebar first showed, with every page pinned", async () => {
    writePinnedWorkspaceTabs(defaultWorkspaceTabs);
    const sessionId = "s-settings-link";
    await openWorkspaceFile(sessionId, "src/linked.ts", { line: 7, commentId: "c1" }, "link");
    const { store } = workspaceTabsSession(sessionId);
    renderPanels([{ conversationId: sessionId }]);
    await waitFor(() =>
      expect(store.tabs().some((tab) => "place" in tab && tab.place.kind === "agents")).toBe(true),
    );
    expect(store.selectedTab()?.place).toMatchObject({ kind: "files", path: "src/linked.ts" });
  });

  it("adds a pinned page that didn't fit once a tab closes", async () => {
    const sessionId = "s-settings-full";
    const full = Array.from({ length: MAX_WORKSPACE_TABS }, (_, index) => ({
      id: `kept-${index}`,
      place: { kind: "files" as const, path: `src/file-${index}.ts` },
      openedBy: "user" as const,
    }));
    saveWorkspaceTabsSession(sessionId, {
      tabs: full,
      selectedTabId: full[0].id,
      timeline: [{ tabId: full[0].id, place: full[0].place }],
      cursor: 0,
      closed: [],
    });
    writePinnedWorkspaceTabs(["tasks"]);
    writeDefaultWorkspaceTab("tasks");
    renderPanels([{ conversationId: sessionId, showTasksTab: true }]);
    const { store } = workspaceTabsSession(sessionId);
    const hasTasks = () => store.tabs().some((tab) => "place" in tab && tab.place.kind === "tasks");
    expect(store.tabs()).toHaveLength(MAX_WORKSPACE_TABS);
    expect(hasTasks()).toBe(false);
    await act(async () => {
      await store.close(full.at(-1)!.id);
    });
    await waitFor(() => expect(hasTasks()).toBe(true));
    expect(store.tabs()).toHaveLength(MAX_WORKSPACE_TABS);
  });
});

describe("pinning a page for every session from its tab's menu", () => {
  it("offers it on a settings page's tab only, labelled by the setting as it changes", async () => {
    renderPanels([{ conversationId: "s-pin-settings", showContentSearch: true }]);
    const { store } = workspaceTabsSession("s-pin-settings");
    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
      await store.open({ place: { kind: "search" } }, { opener: "user" });
    });
    const entryOf = (kind: string) =>
      document
        .querySelector(
          `[data-workspace-tab-id="${store.tabs().find((tab) => "place" in tab && tab.place.kind === kind)!.id}"]`,
        )!
        .closest("[data-tab-strip-entry]")!;
    const menuRows = async (kind: string) => {
      fireEvent.contextMenu(entryOf(kind));
      const rows = (await screen.findAllByRole("menuitem")).map((row) => row.textContent ?? "");
      fireEvent.keyDown(document.activeElement!, { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
      return rows.filter((row) => row.endsWith("for every session"));
    };
    const stored = () => window.localStorage.getItem(PINNED_WORKSPACE_TABS_STORAGE_KEY);

    expect(await menuRows("search")).toEqual([]);
    expect(await menuRows("changes")).toEqual(["Pin for every session"]);
    // A change in Settings relabels the row.
    act(() => writePinnedWorkspaceTabs(["changes"]));
    const pinnedInSettings = stored();
    expect(await menuRows("changes")).toEqual(["Unpin for every session"]);
    act(() => writePinnedWorkspaceTabs([]));
    const unpinnedInSettings = stored();
    expect(await menuRows("changes")).toEqual(["Pin for every session"]);

    // Choosing the row stores what Settings stores.
    fireEvent.contextMenu(entryOf("changes"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Pin for every session" }));
    expect(stored()).toBe(pinnedInSettings);
    // The strip follows the setting, as it does a change in Settings.
    const changesPinned = () =>
      isPinnedTab(store.tabs().find((tab) => "place" in tab && tab.place.kind === "changes")!);
    await waitFor(() => expect(changesPinned()).toBe(true));

    fireEvent.contextMenu(entryOf("changes"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Unpin for every session" }));
    expect(stored()).toBe(unpinnedInSettings);
    await waitFor(() => expect(changesPinned()).toBe(false));
  });
});

describe("recently opened files, for Go to File", () => {
  it("lists a file opened from the Files tree, and from a Search result", async () => {
    renderPanels([{ conversationId: "s-recent-files", showContentSearch: true }]);
    const { store } = workspaceTabsSession("s-recent-files");
    await act(async () => {
      await store.open({ place: { kind: "files" } }, { opener: "user" });
    });
    await waitFor(() => expect(placeViews.latest.get("files:")).toBeDefined());
    const tree = treeFileChosen("src/tree.ts");
    if (tree.type !== "open") throw new Error("the tree opens its file");
    await act(async () => {
      placeViews.latest.get("files:")?.onOpen(tree.link, tree.options);
    });
    await waitFor(() =>
      expect(readRecentWorkspaceFiles("s-recent-files")).toEqual(["src/tree.ts"]),
    );

    await act(async () => {
      await store.open({ place: { kind: "search" } }, { opener: "user" });
    });
    await waitFor(() => expect(contentSearch.onFileSelect).toBeDefined());
    await act(async () => {
      contentSearch.onFileSelect?.("src/found.py", { line: 7 });
    });
    await waitFor(() =>
      expect(readRecentWorkspaceFiles("s-recent-files")).toEqual(["src/found.py", "src/tree.ts"]),
    );
  });
});

describe("pinning a tab from its menu", () => {
  it("keeps keyboard focus on the tab as it is pinned and unpinned", async () => {
    renderPanels([{ conversationId: "s-pin-keeps-focus" }]);
    const { store } = workspaceTabsSession("s-pin-keeps-focus");
    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
      await store.open({ place: { kind: "files" } }, { opener: "user" });
    });
    const changesTab = () =>
      document.querySelector<HTMLElement>(
        `[data-workspace-tab-id="${store.tabs().find((tab) => "place" in tab && tab.place.kind === "changes")!.id}"]`,
      )!;
    const chooseFromItsMenu = async (label: RegExp) => {
      changesTab().focus();
      fireEvent.contextMenu(changesTab().closest("[data-tab-strip-entry]")!);
      fireEvent.click(await screen.findByRole("menuitem", { name: label }));
      // The tab moved to the other group; focus follows it, not the page.
      await waitFor(() => expect(document.activeElement).toBe(changesTab()));
    };
    await chooseFromItsMenu(/^Pin tab/);
    await chooseFromItsMenu(/^Unpin tab/);
  });
});

describe("Switch app from a tab's menu", () => {
  const menuOf = (tabId: string) =>
    fireEvent.contextMenu(
      document
        .querySelector(`[data-workspace-tab-id="${tabId}"]`)!
        .closest("[data-tab-strip-entry]")!,
    );

  it("closes the tab and shows a New tab in its spot, and Reopen brings the tab back", async () => {
    renderPanels([{ conversationId: "s-switch-app" }]);
    const { store } = workspaceTabsSession("s-switch-app");
    const ids: Record<string, string> = {};
    await act(async () => {
      for (const kind of ["changes", "files"] as const) {
        // oxlint-disable-next-line no-await-in-loop -- each tab opens after the one before
        const opened = await store.open(
          { place: { kind } },
          { opener: "user", disposition: "new" },
        );
        if (opened.ok) ids[kind] = opened.tabId;
      }
    });
    const order = () => store.tabs().map((each) => each.id);
    const changesAt = order().indexOf(ids.changes);
    expect(store.selectedTabId()).toBe(ids.files);

    menuOf(ids.changes);
    fireEvent.click(await screen.findByRole("menuitem", { name: SWITCH_APP_LABEL }));
    await waitFor(() => expect(store.findTab(ids.changes)).toBeUndefined());
    const newTab = order()[changesAt];
    expect(store.findTab(newTab)?.place).toEqual({ kind: "new" });
    expect(store.selectedTabId()).toBe(newTab);
    expect(order()).toHaveLength(2);

    // A New tab has no Switch app of its own.
    menuOf(newTab);
    expect(await screen.findByRole("menuitem", { name: /^Close other tabs/ })).toBeVisible();
    expect(screen.queryByRole("menuitem", { name: SWITCH_APP_LABEL })).toBeNull();
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });

    let reopened: string | null = null;
    act(() => {
      reopened = store.reopenClosed();
    });
    expect(store.findTab(reopened!)?.place).toEqual({ kind: "changes" });
    expect(order()[changesAt]).toBe(reopened);
  });

  it("offers no Switch app on a pinned tab", async () => {
    renderPanels([{ conversationId: "s-switch-app-pinned" }]);
    const { store } = workspaceTabsSession("s-switch-app-pinned");
    let pinnedTab = "";
    await act(async () => {
      const opened = await store.open({ place: { kind: "changes" } }, { opener: "user" });
      if (opened.ok) pinnedTab = opened.tabId;
      await store.open({ place: { kind: "files" } }, { opener: "user", disposition: "new" });
    });
    act(() => store.setPinned([pinnedTab], true));
    menuOf(pinnedTab);
    expect(await screen.findByRole("menuitem", { name: /^Unpin tab/ })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: SWITCH_APP_LABEL })).toBeNull();
  });

  it("offers no Switch app on a shell's tab, which can't show another app", async () => {
    renderPanels([{ conversationId: "s-switch-app-shell", terminalKeys: ["terminal:term_1"] }]);
    const { store } = workspaceTabsSession("s-switch-app-shell");
    await act(async () => {
      await store.open({ place: { kind: "terminal", key: "terminal:term_1" } }, { opener: "user" });
    });
    menuOf(store.selectedTabId()!);
    expect(await screen.findByRole("menuitem", { name: /^Close other tabs/ })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: SWITCH_APP_LABEL })).toBeNull();
  });
});

describe("a browser view's tab", () => {
  it("forgets its view once closing the tab closed it, so a link opens a fresh page", async () => {
    const { openBrowserTab, readBrowserTabsState } = await import("@/hooks/useBrowserTabs");
    renderPanels([{ conversationId: "s-web" }]);
    const { store } = workspaceTabsSession("s-web");
    // A chat link opened this view, which the session's browser state lists.
    act(() => {
      openBrowserTab("s-web", "v1");
      store.openBrowserView("v1", { select: true, opener: "user" });
    });
    expect(readBrowserTabsState("s-web").tabs).toEqual(["v1"]);

    act(pressCloseTab);

    await waitFor(() => expect(readBrowserTabsState("s-web").tabs).toEqual([]));
  });

  it("logs a closed view the desktop app couldn't forget, rather than leaving it unhandled", async () => {
    const { fakeMainTabs } = await import("@/components/BrowserPane/agentTools/fakeMainTabs");
    const { loadTabs } = await import("@/components/BrowserPane/agentTools/tabStore");
    const { writeBrowserAgentToolsEnabled } =
      await import("@/components/BrowserPane/agentTools/preferences");
    // The desktop app keeps the session's browser tabs, and closes the view but fails to save.
    const main = fakeMainTabs();
    main.otherWindow("s-web", (record) => ({ ...record, tabs: ["v1"], selected: "v1" }));
    Object.assign(window, {
      omnigentDesktop: {
        browserClose: vi.fn().mockResolvedValue({ ok: true }),
        onBrowserTabsChanged: main.onBrowserTabsChanged,
        browserTabs: async (args: Record<string, unknown>) =>
          args.op === "update"
            ? { ok: false, error: "registry write failed" }
            : main.browserTabs(args),
      },
    });
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      writeBrowserAgentToolsEnabled(true);
      await loadTabs("s-web");
      renderPanels([{ conversationId: "s-web" }]);
      const { store } = workspaceTabsSession("s-web");
      act(() => {
        store.openBrowserView("v1", { select: true, opener: "user" });
      });

      act(pressCloseTab);

      await waitFor(() =>
        expect(warn).toHaveBeenCalledWith(
          expect.stringContaining("Couldn't release the resource of closed workspace tab"),
          expect.anything(),
        ),
      );
      expect(browserTabCount("s-web")).toBe(0);
    } finally {
      Reflect.deleteProperty(window, "omnigentDesktop");
      localStorage.clear();
    }
  });
});

describe("the desktop app's Close (⌘W)", () => {
  type CommandListener = (event: { command: string; browserViewId: string | null }) => void;
  let sendCommand: CommandListener = () => {};
  const close = (focusedViewId: string | null = null) =>
    act(() => sendCommand({ command: "close", browserViewId: focusedViewId }));

  beforeEach(() => {
    Object.assign(window, {
      omnigentDesktop: {
        kind: "electron",
        onDesktopCommand: (callback: CommandListener) => {
          sendCommand = callback;
          return () => {};
        },
        setDesktopCommandState: () => {},
        browserClose: vi.fn().mockResolvedValue({ ok: true }),
      },
    });
  });

  afterEach(() => {
    resetDesktopCommandsForTests();
    Reflect.deleteProperty(window, "omnigentDesktop");
  });

  /** Two tabs open, Files then Diffs, which the strip selects; and the session's own Close. */
  async function twoTabs(conversationId: string, overrides: Partial<PanelOverrides> = {}) {
    const leaveSession = vi.fn();
    renderHook(() => useDesktopCommand("close", leaveSession));
    renderPanels([{ conversationId, ...overrides }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "files" } }, { opener: "user", disposition: "new" });
      await store.open({ place: { kind: "changes" } }, { opener: "user", disposition: "new" });
    });
    const kinds = () => store.tabs().map((tab) => ("place" in tab ? tab.place.kind : "unknown"));
    return { store, kinds, leaveSession };
  }

  it("closes the selected tab while focus is in the sidebar, and keeps the session", async () => {
    const { store, kinds, leaveSession } = await twoTabs("s-desktop-close");
    const diffs = await screen.findByRole("tab", { name: /^Diffs/ });
    act(() => diffs.focus());

    close();
    await waitFor(() => expect(kinds()).not.toContain("changes"));
    expect(kinds()).toContain("files");
    expect(leaveSession).not.toHaveBeenCalled();
    // Focus stays in the sidebar, so the next Close closes the tab shown next.
    await waitFor(() =>
      expect(screen.getByRole("complementary", { name: "Workspace" })).toContainElement(
        document.activeElement as HTMLElement,
      ),
    );
    const next = store.snapshot().selectedTabId;
    expect(next).not.toBeNull();

    close();
    await waitFor(() => expect(store.tabs().map((tab) => tab.id)).not.toContain(next));
    expect(leaveSession).not.toHaveBeenCalled();
  });

  it("owns Close on the tool strip but leaves it to the session from the composer", async () => {
    const host = toolHost();
    const { kinds, leaveSession } = await twoTabs("s-desktop-close-elsewhere", {
      toolStripHost: host,
    });
    const originalUrl = window.location.href;
    onTestFinished(() => window.history.replaceState(null, "", originalUrl));
    window.history.replaceState(null, "", "/c/s-desktop-close-elsewhere");
    leaveSession.mockImplementation(() => window.history.replaceState(null, "", "/"));

    const diffs = within(host).getByRole("button", { name: "Diffs", pressed: true });
    act(() => diffs.focus());
    expect(diffs).toHaveFocus();
    close();
    await waitFor(() => expect(kinds()).not.toContain("changes"));
    expect(kinds()).toContain("files");
    expect(window.location.pathname).toBe("/c/s-desktop-close-elsewhere");
    const remaining = kinds();

    const composer = render(<textarea />).getByRole("textbox");
    act(() => composer.focus());
    expect(composer).toHaveFocus();
    close();
    expect(leaveSession).toHaveBeenCalledTimes(1);
    expect(window.location.pathname).toBe("/");
    expect(kinds()).toEqual(remaining);
  });

  it("closes a web page's tab while the page has focus, and only the sidebar's own pages", async () => {
    const conversationId = "s-desktop-close-page";
    const { store, kinds, leaveSession } = await twoTabs(conversationId);
    act(() => {
      store.openBrowserView("v1", { select: true, opener: "user" });
    });
    expect(kinds()).toContain("web");

    // Another session's page passes Close on.
    close(browserViewId("s-other", "v1"));
    expect(leaveSession).toHaveBeenCalledTimes(1);
    expect(kinds()).toContain("web");

    close(browserViewId(conversationId, "v1"));
    await waitFor(() => expect(kinds()).not.toContain("web"));
    expect(leaveSession).toHaveBeenCalledTimes(1);
  });

  it("leaves Close from a web page shown as a pane to the session, though the sidebar has focus", async () => {
    panesGate.shown = true;
    const conversationId = "s-desktop-close-pane-page";
    const { store, kinds, leaveSession } = await twoTabs(conversationId, {
      appPaneAgentKey: PANE_AGENT_KEY,
    });
    act(() => {
      store.openBrowserView("v1", { select: true, opener: "user" });
    });
    const pageTab = store.snapshot().selectedTabId!;
    const host = document.body.appendChild(document.createElement("div"));
    onTestFinished(() => host.remove());
    act(() => {
      openTabAsPane(conversationId, pageTab, { agentKey: PANE_AGENT_KEY });
      setAppPaneHost(conversationId, pageTab, host);
    });
    // The page shows in its pane; the renderer's focus is still on a sidebar tab.
    const diffs = await screen.findByRole("tab", { name: /^Diffs/ });
    act(() => diffs.focus());

    close(browserViewId(conversationId, "v1"));
    expect(leaveSession).toHaveBeenCalledTimes(1);
    expect(kinds()).toEqual(expect.arrayContaining(["web", "changes"]));
  });
});

describe("a shell's tab", () => {
  it("shows the session's live shell in upstream's terminal view", async () => {
    const { useTerminals } = await import("@/hooks/useTerminals");
    const terminal = {
      id: "term_1",
      name: "term_1:s1",
      terminalName: "zsh",
      sessionKey: "s1",
      running: true,
    };
    const listing = (listCompleteAt: number, error: Error | null = null) =>
      vi.mocked(useTerminals).mockReturnValue({
        terminals: listCompleteAt > 0 ? [terminal] : [],
        isLoading: listCompleteAt === 0,
        error,
        listCompleteAt,
      } as unknown as ReturnType<typeof useTerminals>);
    const panels = [{ conversationId: "s-shell", terminalKeys: ["terminal:term_1"] }];
    // Before the session's shells are listed, the tab connects rather than calling it ended.
    listing(0);
    const view = renderPanels(panels);
    const { store } = workspaceTabsSession("s-shell");
    await act(async () => {
      await store.open({ place: { kind: "terminal", key: "terminal:term_1" } }, { opener: "user" });
    });
    expect(await screen.findByTestId("terminal-tab-connecting")).toHaveTextContent("Connecting…");
    // Its strip tab spins while it connects.
    const stripTab = screen.getByRole("tab", { name: /term_1/ });
    expect(within(stripTab).getByRole("status", { name: "Loading" })).toBeInTheDocument();
    expect(screen.queryByText("This shell has ended")).toBeNull();

    listing(1);
    view.rerender(panels);
    expect(await screen.findByTestId("terminal-view-stub")).toHaveAttribute(
      "data-terminal",
      "term_1",
    );

    // A failed refresh of the list leaves the attached shell on screen, without remounting it.
    const attached = screen.getByTestId("terminal-view-stub");
    listing(2, new Error("offline"));
    view.rerender(panels);
    await waitFor(() => expect(store.resourceState(store.selectedTabId()!)).toBe("unknown"));
    expect(screen.getByTestId("terminal-view-stub")).toBe(attached);
    expect(screen.queryByText("This shell has ended")).toBeNull();

    // While a cleared list reloads, the attached shell's strip tab doesn't spin over its terminal.
    vi.mocked(useTerminals).mockReturnValue({
      terminals: [terminal],
      isLoading: true,
      error: null,
      listCompleteAt: 0,
    } as unknown as ReturnType<typeof useTerminals>);
    view.rerender(panels);
    await waitFor(() => expect(store.resourceState(store.selectedTabId()!)).toBe("unknown"));
    expect(screen.getByTestId("terminal-view-stub")).toBe(attached);
    expect(
      within(screen.getByRole("tab", { name: /term_1/ })).queryByRole("status", {
        name: "Loading",
      }),
    ).toBeNull();
  });

  /** Listed shells, each open in its own tab, the last selected; returns each shell's tab. */
  async function openShells(
    conversationId: string,
    ids: readonly string[],
    overrides: Partial<PanelOverrides> = {},
  ) {
    const { useTerminals } = await import("@/hooks/useTerminals");
    vi.mocked(useTerminals).mockReturnValue({
      terminals: ids.map((id) => ({
        id,
        name: `${id}:s`,
        terminalName: "zsh",
        sessionKey: "s",
        running: true,
      })),
      isLoading: false,
      isFetching: false,
      error: null,
      listCompleteAt: 1,
    } as unknown as ReturnType<typeof useTerminals>);
    const panels = [
      { conversationId, terminalKeys: ids.map((id) => `terminal:${id}`), ...overrides },
    ];
    const view = renderPanels(panels);
    const { store } = workspaceTabsSession(conversationId);
    const tabOf = new Map<string, string>();
    await act(async () => {
      for (const id of ids) {
        // oxlint-disable-next-line no-await-in-loop -- each tab opens after the one before
        const opened = await store.open(
          { place: { kind: "terminal", key: `terminal:${id}` } },
          { opener: "user", disposition: "new" },
        );
        if (opened.ok) tabOf.set(id, opened.tabId);
      }
    });
    const select = (id: string) => act(() => void store.select(tabOf.get(id)!));
    return { view, panels, store, select };
  }

  const shownTerminals = () =>
    screen
      .queryAllByTestId("terminal-view-stub")
      .map((stub) => stub.dataset.terminal)
      .sort();
  const stubOf = (id: string) =>
    screen.queryAllByTestId("terminal-view-stub").find((stub) => stub.dataset.terminal === id) ??
    null;

  it("keeps a shown shell tab's terminal attached while another tab shows, and back", async () => {
    const { select } = await openShells("s-two-shells", ["term_a", "term_b"]);
    select("term_a");
    await waitFor(() => expect(shownTerminals()).toEqual(["term_a", "term_b"]));
    const attached = screen.getAllByTestId("terminal-view-stub");
    act(() => void openWorkspaceNewTab("s-two-shells"));
    select("term_a");
    // The same two terminals, never remounted.
    expect(attached.every((stub) => stub.isConnected)).toBe(true);
    expect(shownTerminals()).toEqual(["term_a", "term_b"]);
  });

  it(`keeps the ${MOUNTED_SHELL_TAB_LIMIT} most recently shown shells attached, and reconnects an older one`, async () => {
    const ids = Array.from({ length: MOUNTED_SHELL_TAB_LIMIT + 2 }, (_, index) => `term_${index}`);
    const { select } = await openShells("s-many-shells", ids);
    for (const id of ids) select(id);
    await waitFor(() => expect(shownTerminals()).toHaveLength(MOUNTED_SHELL_TAB_LIMIT));
    // The two shown longest ago let their terminals go.
    expect(stubOf("term_0")).toBeNull();
    expect(stubOf("term_1")).toBeNull();
    const newest = stubOf(ids.at(-1)!);

    select("term_0");
    await waitFor(() => expect(stubOf("term_0")).not.toBeNull());
    expect(shownTerminals()).toHaveLength(MOUNTED_SHELL_TAB_LIMIT);
    // It takes the place of the next oldest; the newest stays as it was.
    expect(stubOf("term_2")).toBeNull();
    expect(stubOf(ids.at(-1)!)).toBe(newest);
  });

  it("counts a selected split's every shell against the budget, though it joins an evicted one", async () => {
    panesGate.shown = true;
    const ids = Array.from({ length: MOUNTED_SHELL_TAB_LIMIT + 1 }, (_, index) => `term_${index}`);
    const { select } = await openShells("s-split-budget", ids, { permissionLevel: LEVEL_OWNER });
    for (const id of ids) select(id);
    await waitFor(() => expect(stubOf("term_0")).toBeNull());
    // The newest shell and the evicted oldest become one sidebar split, which then shows.
    act(() =>
      updateTerminalGroups("s-split-budget", () => [
        {
          id: "g_newest_oldest",
          split: {
            layout: {
              axis: "columns",
              ratio: 0.5,
              children: ["terminal:term_8", "terminal:term_0"],
            },
            focusedKey: "terminal:term_8",
          },
        },
      ]),
    );
    await waitFor(() => expect(stubOf("term_0")).not.toBeNull());
    expect(shownTerminals()).toHaveLength(MOUNTED_SHELL_TAB_LIMIT);
  });

  it("keeps only the selected split's shells attached while the sidebar is closed", async () => {
    panesGate.shown = true;
    const { view, panels, select } = await openShells(
      "s-closed-split",
      ["term_a", "term_b", "term_c"],
      { permissionLevel: LEVEL_OWNER },
    );
    act(() =>
      updateTerminalGroups("s-closed-split", () => [
        {
          id: "g_ab",
          split: {
            layout: {
              axis: "columns",
              ratio: 0.5,
              children: ["terminal:term_a", "terminal:term_b"],
            },
            focusedKey: "terminal:term_a",
          },
        },
      ]),
    );
    select("term_c");
    select("term_a");
    await waitFor(() => expect(shownTerminals()).toEqual(["term_a", "term_b", "term_c"]));
    view.rerender(panels.map((current) => ({ ...current, open: false })));
    await waitFor(() => expect(shownTerminals()).toEqual(["term_a", "term_b"]));
  });

  it("selects a split shell's tab as its pane takes focus, in place of the current step", async () => {
    panesGate.shown = true;
    const { store, select } = await openShells("s-split-focus", ["term_a", "term_b", "term_c"], {
      permissionLevel: LEVEL_OWNER,
    });
    act(() =>
      updateTerminalGroups("s-split-focus", () => [
        {
          id: "g_ab",
          split: {
            layout: {
              axis: "columns",
              ratio: 0.5,
              children: ["terminal:term_a", "terminal:term_b"],
            },
            focusedKey: "terminal:term_a",
          },
        },
      ]),
    );
    select("term_c");
    select("term_a");
    const tabA = store.selectedTabId();
    await waitFor(() => expect(stubOf("term_b")).not.toBeNull());
    fireEvent.focusIn(stubOf("term_b")!);
    const tabB = store.selectedTab();
    expect(tabB?.binding).toEqual({ kind: "terminal", key: "terminal:term_b" });
    // The step a's selection made is b's now, so Back goes where it would have from a.
    expect(store.history.canGoForward()).toBe(false);
    await act(async () => void (await store.go("back")));
    expect(store.selectedTab()?.binding).toEqual({ kind: "terminal", key: "terminal:term_c" });
    expect(store.selectedTabId()).not.toBe(tabA);
    // A shell outside the shown split taking focus selects nothing.
    select("term_a");
    fireEvent.focusIn(stubOf("term_c")!);
    expect(store.selectedTabId()).toBe(tabA);
  });

  it.each<[string, () => readonly TerminalGroup[]]>([
    ["goes", () => []],
    [
      "becomes a/c",
      () => [
        {
          id: "g_ac",
          split: {
            layout: {
              axis: "columns",
              ratio: 0.5,
              children: ["terminal:term_a", "terminal:term_c"],
            },
            focusedKey: "terminal:term_a",
          },
        },
      ],
    ],
  ])(
    "selects nothing for focus from a split that %s before the sidebar rerenders",
    async (_change, nextGroups) => {
      const conversationId = `s-split-stale-${nextGroups().length}`;
      panesGate.shown = true;
      const { store, select } = await openShells(conversationId, ["term_a", "term_b", "term_c"], {
        permissionLevel: LEVEL_OWNER,
      });
      act(() =>
        updateTerminalGroups(conversationId, () => [
          {
            id: "g_ab",
            split: {
              layout: {
                axis: "columns",
                ratio: 0.5,
                children: ["terminal:term_a", "terminal:term_b"],
              },
              focusedKey: "terminal:term_a",
            },
          },
        ]),
      );
      select("term_a");
      const tabA = store.selectedTabId();
      await waitFor(() => expect(stubOf("term_b")).not.toBeNull());
      const paneB = stubOf("term_b")!;
      const visits = store.history.state.visits;
      // The split changes and b's focus lands in one batch, before the panel renders again.
      act(() => {
        updateTerminalGroups(conversationId, nextGroups);
        paneB.dispatchEvent(new FocusEvent("focusin", { bubbles: true }));
      });
      expect(store.selectedTabId()).toBe(tabA);
      expect(store.history.state.visits).toEqual(visits);
    },
  );

  describe("a sidebar split's strip entry", () => {
    /** Shells a, b and c with a and b split, a focused and selected. */
    async function splitAB(conversationId: string, overrides: Partial<PanelOverrides> = {}) {
      panesGate.shown = true;
      const opened = await openShells(conversationId, ["term_a", "term_b", "term_c"], {
        permissionLevel: LEVEL_OWNER,
        ...overrides,
      });
      act(() =>
        updateTerminalGroups(conversationId, () => [
          {
            id: "g_ab",
            split: {
              layout: {
                axis: "columns",
                ratio: 0.5,
                children: ["terminal:term_a", "terminal:term_b"],
              },
              focusedKey: "terminal:term_a",
            },
          },
        ]),
      );
      opened.select("term_a");
      return opened;
    }
    const stripNames = () => screen.getAllByRole("tab").map((tab) => tab.textContent);

    it("shows the split once, named for its focused shell, and follows focus", async () => {
      await splitAB("s-group-entry");
      await waitFor(() => expect(stripNames()).toEqual(["term_a:s +1", "term_c:s"]));
      const entry = screen.getByRole("tab", { name: /term_a:s \+1/ });
      expect(entry).toHaveAttribute("aria-selected", "true");
      await waitFor(() => expect(stubOf("term_b")).not.toBeNull());
      fireEvent.focusIn(stubOf("term_b")!);
      await waitFor(() => expect(stripNames()).toEqual(["term_b:s +1", "term_c:s"]));
      expect(screen.getByRole("tab", { name: /term_b:s \+1/ })).toHaveAttribute(
        "aria-selected",
        "true",
      );
    });

    it("keeps each shell's own tab where splits aren't allowed", async () => {
      await splitAB("s-group-editor", { permissionLevel: LEVEL_EDIT });
      await waitFor(() => expect(stripNames()).toEqual(["term_a:s", "term_b:s", "term_c:s"]));
    });

    it("closes the split whole from its ×, asking once, and keeps it on Cancel", async () => {
      const confirmCloseShells = vi.fn(async () => false);
      const endShell = vi.fn(async () => true);
      const { store } = await splitAB("s-group-close", { confirmCloseShells, endShell });
      const close = await screen.findByRole("button", { name: "Close term_a:s +1" });
      await userEvent.click(close);
      await waitFor(() =>
        expect(confirmCloseShells).toHaveBeenCalledExactlyOnceWith([
          "terminal:term_a",
          "terminal:term_b",
        ]),
      );
      expect(endShell).not.toHaveBeenCalled();
      expect(store.tabs()).toHaveLength(3);

      confirmCloseShells.mockResolvedValue(true);
      await userEvent.click(screen.getByRole("button", { name: "Close term_a:s +1" }));
      await waitFor(() => expect(store.tabs()).toHaveLength(1));
      expect(endShell.mock.calls).toEqual([["terminal:term_a"], ["terminal:term_b"]]);
      expect(confirmCloseShells).toHaveBeenCalledTimes(2);
    });

    it("closes the split whole from Close tab's chord and from its menu", async () => {
      const confirmCloseShells = vi.fn(async () => true);
      const confirmCloseShell = vi.fn(async () => true);
      const endShell = vi.fn(async () => true);
      const { store } = await splitAB("s-group-chord", {
        confirmCloseShells,
        confirmCloseShell,
        endShell,
      });
      await screen.findByRole("tab", { name: /term_a:s \+1/ });
      act(pressCloseTab);
      await waitFor(() => expect(store.tabs()).toHaveLength(1));
      expect(confirmCloseShells).toHaveBeenCalledOnce();
      expect(confirmCloseShell).not.toHaveBeenCalled();

      cleanup();
      const second = await splitAB("s-group-menu", { confirmCloseShells, endShell });
      const entry = await screen.findByRole("tab", { name: /term_a:s \+1/ });
      fireEvent.contextMenu(entry.closest("[data-tab-strip-entry]")!);
      expect(screen.queryByRole("menuitem", { name: /^Pin tab/ })).toBeNull();
      fireEvent.click(await screen.findByRole("menuitem", { name: "Close split" }));
      await waitFor(() => expect(second.store.tabs()).toHaveLength(1));
    });

    it("keeps a shell that won't end in a consistent strip, and says which", async () => {
      const failed = vi.spyOn(toast, "error").mockImplementation(() => "");
      const endShell = vi.fn(async (key: string) => key !== "terminal:term_b");
      const { store } = await splitAB("s-group-partial", { endShell });
      await userEvent.click(await screen.findByRole("button", { name: "Close term_a:s +1" }));
      await waitFor(() =>
        expect(failed).toHaveBeenCalledExactlyOnceWith(
          "Couldn't close term_b:s. It's still running.",
          STAYS_UNTIL_DISMISSED,
        ),
      );
      // a's tab went; b's and c's stay, with the selection on one of them and history agreeing.
      const remaining = store.tabs().map((tab) => ("binding" in tab ? tab.binding : undefined));
      expect(remaining).toEqual([
        { kind: "terminal", key: "terminal:term_b" },
        { kind: "terminal", key: "terminal:term_c" },
      ]);
      const selected = store.selectedTabId();
      expect(store.tabs().some((tab) => tab.id === selected)).toBe(true);
      expect(store.history.state.visits[store.history.state.cursor]?.tabId).toBe(selected);
      failed.mockRestore();
    });

    it("names every shell that kept running in one message", async () => {
      const failed = vi.spyOn(toast, "error").mockImplementation(() => "");
      onTestFinished(() => failed.mockRestore());
      const endShell = vi.fn(async () => false);
      const { store } = await splitAB("s-group-all-fail", { endShell });
      await userEvent.click(await screen.findByRole("button", { name: "Close term_a:s +1" }));
      await waitFor(() => expect(endShell).toHaveBeenCalledTimes(2));
      await waitFor(() =>
        expect(failed).toHaveBeenCalledExactlyOnceWith(
          "Couldn't close term_a:s and term_b:s. They're still running.",
          STAYS_UNTIL_DISMISSED,
        ),
      );
      expect(store.tabs()).toHaveLength(3);
    });

    it("ends every shell the split names, though a member has no tab", async () => {
      const endShell = vi.fn(async () => true);
      const { store } = await splitAB("s-group-tabless", { endShell });
      const tabB = store
        .tabs()
        .find(
          (tab) =>
            "binding" in tab &&
            tab.binding?.kind === "terminal" &&
            tab.binding.key === "terminal:term_b",
        )!.id;
      // A restored split whose second shell's tab is gone; closing that tab ends nothing.
      await act(async () => void (await store.close(tabB)));
      await userEvent.click(await screen.findByRole("button", { name: "Close term_a:s +1" }));
      await waitFor(() => expect(endShell).toHaveBeenCalledTimes(2));
      expect(endShell.mock.calls).toEqual([["terminal:term_a"], ["terminal:term_b"]]);
    });

    it("ends nothing when the split changes while its close is asking", async () => {
      let answer!: (confirmed: boolean) => void;
      const confirmCloseShells = vi.fn(
        () =>
          new Promise<boolean>((resolve) => {
            answer = resolve;
          }),
      );
      const endShell = vi.fn(async () => true);
      const { store } = await splitAB("s-group-changed", { confirmCloseShells, endShell });
      await userEvent.click(await screen.findByRole("button", { name: "Close term_a:s +1" }));
      await waitFor(() => expect(confirmCloseShells).toHaveBeenCalledOnce());
      act(() =>
        updateTerminalGroups("s-group-changed", () => [
          {
            id: "g_ab",
            split: {
              layout: {
                axis: "columns",
                ratio: 0.5,
                children: ["terminal:term_a", "terminal:term_c"],
              },
              focusedKey: "terminal:term_a",
            },
          },
        ]),
      );
      await act(async () => answer(true));
      await act(async () => {});
      expect(endShell).not.toHaveBeenCalled();
      expect(store.tabs()).toHaveLength(3);
    });

    it("moves a split's tabs together with ⌥⇧→, and a tab past them whole", async () => {
      const { store } = await splitAB("s-group-move");
      await waitFor(() => expect(stripNames()).toEqual(["term_a:s +1", "term_c:s"]));
      fireEvent.keyDown(screen.getByRole("tab", { name: /term_a:s \+1/ }), {
        key: "ArrowRight",
        altKey: true,
        shiftKey: true,
      });
      expect(stripNames()).toEqual(["term_c:s", "term_a:s +1"]);
      const keys = () =>
        store
          .tabs()
          .map((tab) =>
            "binding" in tab && tab.binding?.kind === "terminal" ? tab.binding.key : "",
          );
      expect(keys()).toEqual(["terminal:term_c", "terminal:term_a", "terminal:term_b"]);
      // c moving right past the split lands after it, not between its tabs.
      fireEvent.keyDown(screen.getByRole("tab", { name: "term_c:s" }), {
        key: "ArrowRight",
        altKey: true,
        shiftKey: true,
      });
      expect(stripNames()).toEqual(["term_a:s +1", "term_c:s"]);
      expect(keys()).toEqual(["terminal:term_a", "terminal:term_b", "terminal:term_c"]);
    });

    it("keeps a split at the strip's end where it is, its tabs in their order", async () => {
      const { store, select } = await splitAB("s-group-edge");
      // b, the split's second tab, has its focus, so the split goes by b's tab.
      fireEvent.focusIn((await waitFor(() => stubOf("term_b")))!);
      select("term_b");
      await waitFor(() => expect(stripNames()).toEqual(["term_b:s +1", "term_c:s"]));
      // ⌘K goes by the strip's entries: the split is the first, though b is the second tab.
      const moveLeft = registeredPaletteCommands().find(
        (command) => command.label === "Move workspace tab left",
      );
      expect(isCommandAvailable(moveLeft?.availability)).toBe(false);
      const keys = () =>
        store
          .tabs()
          .map((tab) =>
            "binding" in tab && tab.binding?.kind === "terminal" ? tab.binding.key : "",
          );
      fireEvent.keyDown(screen.getByRole("tab", { name: /term_b:s \+1/ }), {
        key: "ArrowLeft",
        altKey: true,
        shiftKey: true,
      });
      expect(stripNames()).toEqual(["term_b:s +1", "term_c:s"]);
      expect(keys()).toEqual(["terminal:term_a", "terminal:term_b", "terminal:term_c"]);
    });

    it("moves a tab past a whole entry when the split's tabs aren't side by side", async () => {
      panesGate.shown = true;
      const { store, select } = await openShells(
        "s-group-scattered",
        ["term_a", "term_b", "term_c", "term_d"],
        { permissionLevel: LEVEL_OWNER },
      );
      // a and c split, with b between their tabs: the strip shows the split, b, then d.
      act(() =>
        updateTerminalGroups("s-group-scattered", () => [
          {
            id: "g_ac",
            split: {
              layout: {
                axis: "columns",
                ratio: 0.5,
                children: ["terminal:term_a", "terminal:term_c"],
              },
              focusedKey: "terminal:term_a",
            },
          },
        ]),
      );
      select("term_b");
      await waitFor(() => expect(stripNames()).toEqual(["term_a:s +1", "term_b:s", "term_d:s"]));
      fireEvent.keyDown(screen.getByRole("tab", { name: "term_b:s" }), {
        key: "ArrowRight",
        altKey: true,
        shiftKey: true,
      });
      expect(stripNames()).toEqual(["term_a:s +1", "term_d:s", "term_b:s"]);
      expect(store.tabs()).toHaveLength(4);
    });

    it("offers Move right in a tab's menu by its place among the entries, past a split", async () => {
      panesGate.shown = true;
      const { store } = await openShells(
        "s-group-menu-move",
        ["term_a", "term_b", "term_c", "term_d"],
        {
          permissionLevel: LEVEL_OWNER,
        },
      );
      act(() =>
        updateTerminalGroups("s-group-menu-move", () => [
          {
            id: "g_ab",
            split: {
              layout: {
                axis: "columns",
                ratio: 0.5,
                children: ["terminal:term_a", "terminal:term_b"],
              },
              focusedKey: "terminal:term_a",
            },
          },
        ]),
      );
      await waitFor(() => expect(stripNames()).toEqual(["term_a:s +1", "term_c:s", "term_d:s"]));
      // c is the third tab but the second entry: d still follows it.
      fireEvent.contextMenu(
        screen.getByRole("tab", { name: "term_c:s" }).closest("[data-tab-strip-entry]")!,
      );
      const moveRight = await screen.findByRole("menuitem", { name: /^Move right/ });
      expect(moveRight).not.toHaveAttribute("data-disabled");
      fireEvent.click(moveRight);
      expect(stripNames()).toEqual(["term_a:s +1", "term_d:s", "term_c:s"]);
      expect(store.tabs()).toHaveLength(4);
    });

    it("unpins a pinned shell as it joins a split", async () => {
      const { store } = await openShells("s-group-pin", ["term_a", "term_b", "term_c"], {
        permissionLevel: LEVEL_OWNER,
      });
      const tabOf = (key: string) =>
        store
          .tabs()
          .find(
            (tab) =>
              "binding" in tab && tab.binding?.kind === "terminal" && tab.binding.key === key,
          )!.id;
      act(() => store.setPinned([tabOf("terminal:term_b")], true));
      expect(isPinnedTab(store.findTab(tabOf("terminal:term_b"))!)).toBe(true);
      panesGate.shown = true;
      act(() =>
        updateTerminalGroups("s-group-pin", () => [
          {
            id: "g_bc",
            split: {
              layout: {
                axis: "columns",
                ratio: 0.5,
                children: ["terminal:term_b", "terminal:term_c"],
              },
              focusedKey: "terminal:term_b",
            },
          },
        ]),
      );
      await waitFor(() =>
        expect(isPinnedTab(store.findTab(tabOf("terminal:term_b"))!)).toBe(false),
      );
    });
  });

  it("keeps a shell's tab that won't end, and says so once, naming it", async () => {
    const failed = vi.spyOn(toast, "error").mockImplementation(() => "");
    onTestFinished(() => failed.mockRestore());
    const endShell = vi.fn(async () => false);
    const { store, select } = await openShells("s-shell-close-fails", ["term_a", "term_b"], {
      endShell,
    });
    select("term_a");
    await userEvent.click(await screen.findByRole("button", { name: "Close term_a:s" }));
    await waitFor(() =>
      expect(failed).toHaveBeenCalledExactlyOnceWith(
        "Couldn't close term_a:s. It's still running.",
        STAYS_UNTIL_DISMISSED,
      ),
    );
    expect(endShell).toHaveBeenCalledExactlyOnceWith("terminal:term_a");
    expect(store.tabs()).toHaveLength(2);
  });

  it("keeps only the selected shell attached while the sidebar is closed", async () => {
    const { view, panels, select } = await openShells("s-closed", ["term_a", "term_b"]);
    select("term_a");
    select("term_b");
    await waitFor(() => expect(shownTerminals()).toEqual(["term_a", "term_b"]));
    view.rerender(panels.map((current) => ({ ...current, open: false })));
    await waitFor(() => expect(shownTerminals()).toEqual(["term_b"]));
  });

  it("leaves out a shell the main view shows, and says where it is", async () => {
    renderHook(() => usePublishMainTerminalKeys("s-main-shows", ["terminal:term_b"]));
    await openShells("s-main-shows", ["term_a", "term_b"]);
    expect(await screen.findByText("This shell is open in the Terminal view.")).toBeVisible();
    expect(stubOf("term_b")).toBeNull();
  });

  it("keeps a split shell's tab, saying where it is, where tabs can't show as panes", async () => {
    // The panes view split this shell beside the agent; this sidebar has no agent pane key.
    panesGate.shown = true;
    const conversationId = "s-split-no-pane-key";
    updatePaneSplit(conversationId, () => ({
      layout: { axis: "columns", ratio: 0.5, children: ["terminal:agent", "terminal:term_b"] },
      focusedKey: "terminal:term_b",
    }));
    renderHook(() => usePublishMainTerminalKeys(conversationId, ["terminal:term_b"]));
    const { store, select } = await openShells(conversationId, ["term_a", "term_b"], {
      permissionLevel: LEVEL_OWNER,
    });
    select("term_b");
    expect(await screen.findByText("This shell is open in the Terminal view.")).toBeVisible();
    expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual([
      expect.stringMatching(/term_a/),
      expect.stringMatching(/term_b/),
    ]);
    expect(store.selectedTab()?.place).toEqual({ kind: "terminal", key: "terminal:term_b" });
  });

  it("mounts a saved split's shell while no view shows that split", async () => {
    // The panes view is on, but the main view fell back and shows no split.
    panesGate.shown = true;
    updatePaneSplit("s-split-unshown", () => ({
      layout: { axis: "columns", ratio: 0.5, children: ["terminal:agent", "terminal:term_b"] },
      focusedKey: "terminal:term_b",
    }));
    await openShells("s-split-unshown", ["term_a", "term_b"]);
    await waitFor(() => expect(stubOf("term_b")).not.toBeNull());
    expect(screen.queryByText("This shell is open in the Terminal view.")).toBeNull();
  });

  it("opens a shell's tab when a pane asks, as its own open does", async () => {
    const openTerminalTab = vi.fn();
    await openShells("s-open-request", ["term_a", "term_b"], { openTerminalTab });
    act(() => requestTerminalOpen("s-open-request", { key: "terminal:term_a", focus: false }));
    expect(openTerminalTab).toHaveBeenCalledExactlyOnceWith("terminal:term_a", { focus: false });
  });

  it("leaves a pane's open request to the session's own sidebar, not a grid cell's", async () => {
    const openTerminalTab = vi.fn();
    await openShells("s-open-grid", ["term_a", "term_b"], { openTerminalTab, contained: true });
    act(() => requestTerminalOpen("s-open-grid", { key: "terminal:term_a", focus: true }));
    expect(openTerminalTab).not.toHaveBeenCalled();
  });

  /** The session's shell list as the panel reads it. */
  async function listShells(state: {
    error?: Error;
    isFetching?: boolean;
    listCompleteAt?: number;
  }) {
    const { useTerminals } = await import("@/hooks/useTerminals");
    vi.mocked(useTerminals).mockReturnValue({
      terminals: [],
      isLoading: false,
      isFetching: false,
      error: null,
      listCompleteAt: 0,
      ...state,
    } as unknown as ReturnType<typeof useTerminals>);
  }

  it("offers Try Again when the session's shells can't be listed, which asks for them again", async () => {
    await listShells({ error: new Error("offline") });
    const cancel = vi.spyOn(queryClient, "cancelQueries");
    const refetch = vi.spyOn(queryClient, "refetchQueries");
    const panels = [{ conversationId: "s-shell-down", terminalKeys: ["terminal:term_1"] }];
    const view = renderPanels(panels);
    const { store } = workspaceTabsSession("s-shell-down");
    await act(async () => {
      await store.open({ place: { kind: "terminal", key: "terminal:term_1" } }, { opener: "user" });
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't connect to this terminal");
    expect(screen.queryByTestId("terminal-view-stub")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Try Again" }));
    expect(refetch).toHaveBeenCalledWith(
      { queryKey: terminalsQueryKey("s-shell-down") },
      { cancelRefetch: false },
    );
    expect(cancel).not.toHaveBeenCalled();

    // While the list is asked for again, the tab connects; a failed answer shows the failure again.
    await listShells({ error: new Error("offline"), isFetching: true });
    view.rerender(panels);
    expect(await screen.findByTestId("terminal-tab-connecting")).toBeInTheDocument();
    await listShells({ error: new Error("offline") });
    view.rerender(panels);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't connect to this terminal");
  });

  describe("a shell the loaded list doesn't show", () => {
    beforeEach(async () => {
      await listShells({ listCompleteAt: 1 });
      vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout"] });
    });
    afterEach(() => vi.useRealTimers());
    const openUnlisted = async (conversationId: string) => {
      const { store } = workspaceTabsSession(conversationId);
      await act(async () => {
        await store.open(
          { place: { kind: "terminal", key: "terminal:term_9" } },
          { opener: "user" },
        );
      });
      expect(store.resourceState(store.selectedTabId()!)).toBe("unknown");
    };
    const advance = async (ms: number) => {
      await act(async () => {
        vi.advanceTimersByTime(ms);
      });
    };
    const connecting = () => screen.queryByTestId("terminal-tab-connecting") !== null;

    it("stops connecting after the limit", async () => {
      renderPanels([{ conversationId: "s-shell-unlisted", terminalKeys: [] }]);
      await openUnlisted("s-shell-unlisted");
      expect(connecting()).toBe(true);
      await advance(SHELL_LIST_LIMIT_MS + 1_000);
      expect(screen.getByRole("alert")).toHaveTextContent("Couldn't connect to this terminal");
    });

    it("still stops after the limit when another panel replaces the one it opened in", async () => {
      const panels = [{ conversationId: "s-shell-replaced", terminalKeys: [] }];
      const view = renderPanels(panels);
      await openUnlisted("s-shell-replaced");
      await advance(SHELL_LIST_LIMIT_MS - 5_000);
      view.rerender([]);
      view.rerender(panels);
      expect(connecting()).toBe(true);
      await advance(6_000);
      expect(screen.getByRole("alert")).toHaveTextContent("Couldn't connect to this terminal");
    });

    it("asks again on each Try Again, with the limit starting over each time", async () => {
      const refetch = vi.spyOn(queryClient, "refetchQueries");
      renderPanels([{ conversationId: "s-shell-retry", terminalKeys: [] }]);
      await openUnlisted("s-shell-retry");
      const timeOutThenTryAgain = async (attempt: number) => {
        await advance(SHELL_LIST_LIMIT_MS + 1_000);
        fireEvent.click(screen.getByRole("button", { name: "Try Again" }));
        expect(refetch).toHaveBeenCalledTimes(attempt);
        expect(connecting()).toBe(true);
        await advance(SHELL_LIST_LIMIT_MS - 1_000);
        expect(connecting()).toBe(true);
      };
      await timeOutThenTryAgain(1);
      await timeOutThenTryAgain(2);
    });
  });

  it.each([
    [{ kind: "host_offline", isOwner: true } as const, "Host is offline"],
    [{ kind: "runner_asleep" } as const, "Session isn't running"],
  ])("says why a shell can't connect while the session reads %o", async (liveness, title) => {
    const { useTerminals } = await import("@/hooks/useTerminals");
    vi.mocked(useTerminals).mockReturnValue({
      terminals: [],
      isLoading: true,
      error: null,
      listCompleteAt: 0,
    } as unknown as ReturnType<typeof useTerminals>);
    const conversationId = `s-shell-${liveness.kind}`;
    renderPanels([{ conversationId, terminalKeys: ["terminal:term_1"], liveness }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "terminal", key: "terminal:term_1" } }, { opener: "user" });
    });
    expect(await screen.findByTestId("terminal-tab-status")).toHaveTextContent(title);
    expect(screen.queryByTestId("terminal-tab-connecting")).toBeNull();
  });

  it.each([
    [LEVEL_READ, "a viewer"],
    [LEVEL_EDIT, "an editor"],
    [LEVEL_OWNER, "the owner"],
  ])(
    "gives the relaunch command for a stopped session with no host only to its owner (%i, %s)",
    async (permissionLevel) => {
      await listShells({});
      const conversationId = `s-shell-stranded-${permissionLevel}`;
      renderPanels([
        {
          conversationId,
          terminalKeys: ["terminal:term_1"],
          liveness: { kind: "local_stranded" },
          permissionLevel,
        },
      ]);
      const { store } = workspaceTabsSession(conversationId);
      await act(async () => {
        await store.open(
          { place: { kind: "terminal", key: "terminal:term_1" } },
          { opener: "user" },
        );
      });
      const status = await screen.findByTestId("terminal-tab-status");
      expect(status).toHaveTextContent(LOCAL_RECONNECT_TITLE);
      const owner = permissionLevel === LEVEL_OWNER;
      expect(status).toHaveTextContent(owner ? LOCAL_RECONNECT_DESCRIPTION : OWNER_RECONNECT_HINT);
      expect(status.textContent?.includes(`--resume ${conversationId}`)).toBe(owner);
    },
  );

  it.each([
    [LEVEL_READ, "a viewer"],
    [LEVEL_EDIT, "an editor"],
    [LEVEL_OWNER, "the owner"],
  ])(
    "lets someone who can edit resume a session that isn't running from its shell tab, once while it's on its way (%i, %s)",
    async (permissionLevel) => {
      const { useTerminals } = await import("@/hooks/useTerminals");
      const { retrySession } = await import("@/lib/sessionsApi");
      vi.mocked(retrySession).mockReset();
      vi.mocked(useTerminals).mockReturnValue({
        terminals: [],
        isLoading: true,
        error: null,
        listCompleteAt: 0,
      } as unknown as ReturnType<typeof useTerminals>);
      let answer: () => void = () => {};
      vi.mocked(retrySession).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            answer = () => resolve({} as never);
          }),
      );
      const conversationId = `s-shell-asleep-${permissionLevel}`;
      renderPanels([
        {
          conversationId,
          terminalKeys: ["terminal:term_1"],
          liveness: { kind: "runner_asleep" },
          permissionLevel,
        },
      ]);
      const { store } = workspaceTabsSession(conversationId);
      await act(async () => {
        await store.open(
          { place: { kind: "terminal", key: "terminal:term_1" } },
          { opener: "user" },
        );
      });
      const status = await screen.findByTestId("terminal-tab-status");
      if (permissionLevel === LEVEL_READ) {
        expect(status).toHaveTextContent(VIEWER_RESUME_HINT);
        expect(screen.queryByRole("button", { name: "Resume session" })).toBeNull();
        expect(retrySession).not.toHaveBeenCalled();
        return;
      }
      const resume = screen.getByRole("button", { name: "Resume session" });
      await userEvent.click(resume);
      await userEvent.click(resume);
      expect(retrySession).toHaveBeenCalledTimes(1);
      expect(retrySession).toHaveBeenCalledWith(conversationId);
      await act(async () => answer());
      await waitFor(() => expect(resume).not.toBeDisabled());
    },
  );
});

describe("closing a group of tabs", () => {
  it("closes every file tab from ⌘K and every page from the All tabs heading", async () => {
    const conversationId = "s-close-groups";
    renderPanels([{ conversationId }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "files", path: "a.md" } }, { opener: "user" });
      await store.open({ place: { kind: "files", path: "b.md" } }, { opener: "user" });
      await store.open({ place: { kind: "web", url: "https://example.com" } }, { opener: "user" });
      await store.open({ place: { kind: "agents" } }, { opener: "user" });
    });
    const kinds = () => store.tabs().map((tab) => ("place" in tab ? tab.place.kind : "unknown"));
    expect(kinds()).toEqual(expect.arrayContaining(["files", "files", "web", "agents"]));

    const closeFiles = await waitFor(() => {
      const command = listedPaletteCommands().find(
        (candidate) => candidate.id === `workspace:${conversationId}:tab-action:close-file-tabs`,
      );
      expect(command?.label).toBe("Close all file tabs");
      return command!;
    });
    act(() => closeFiles.run());
    await waitFor(() => expect(kinds()).not.toContain("files"));
    expect(kinds()).toEqual(expect.arrayContaining(["web", "agents"]));

    await userEvent.click(screen.getByRole("button", { name: "All tabs" }));
    expect(await screen.findByRole("group", { name: /^Pages 1/ })).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Close all page tabs" }));
    await waitFor(() => expect(kinds()).not.toContain("web"));
    // The list stays open on what's left: the tab on screen, which leads outside any group.
    expect(screen.getByRole("option", { name: /Current/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Close all/ })).toBeNull();
  });

  it("closes the merged pull requests' tabs, PR files too, but keeps open and pinned ones", async () => {
    const conversationId = "s-close-merged";
    const merged = "https://github.example.com/acme/repo/pull/1";
    const open = "https://github.example.com/acme/repo/pull/2";
    const pinnedMerged = "https://github.example.com/acme/repo/pull/3";
    const pr = (url: string, number: number, state: string) =>
      ({ url, number, title: `Change ${number}`, state, is_draft: false }) as PullRequest;
    knownPullRequests.facts = {
      linked: [],
      details: new Map([
        [merged, pr(merged, 1, "MERGED")],
        [open, pr(open, 2, "OPEN")],
        [pinnedMerged, pr(pinnedMerged, 3, "MERGED")],
      ]),
    };
    renderPanels([{ conversationId }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      // One at a time, so the tabs open in this order.
      await store.open(
        { place: { kind: "pull", url: merged, view: "summary" } },
        { opener: "user" },
      );
      await store.open({ place: { kind: "pull", url: open, view: "summary" } }, { opener: "user" });
      await store.open(
        { place: { kind: "pull", url: pinnedMerged, view: "summary" } },
        { opener: "user" },
      );
      await store.open(
        { place: { kind: "pull", url: merged, view: "changes", path: "a.ts" } },
        { opener: "user", disposition: "new" },
      );
      await store.open({ place: { kind: "agents" } }, { opener: "user" });
    });
    const pinned = store
      .tabs()
      .find((tab) => "place" in tab && "url" in tab.place && tab.place.url === pinnedMerged)!;
    act(() => store.setPinned([pinned.id], true));
    const urls = () =>
      store
        .tabs()
        .flatMap((tab) => ("place" in tab && tab.place.kind === "pull" ? [tab.place.url] : []));

    await userEvent.click(screen.getByRole("button", { name: "All tabs" }));
    const pulls = await screen.findByRole("group", { name: /^Pull requests 4/ });
    expect(within(pulls).getByRole("option", { name: /#2 Change 2/ })).toHaveTextContent("Open");
    await userEvent.click(screen.getByRole("button", { name: "Close merged pull request tabs" }));
    await waitFor(() => expect(urls()).toEqual([pinnedMerged, open]));
    // Nothing merged is left to close but the pinned tab, which stays.
    expect(screen.queryByRole("button", { name: "Close merged pull request tabs" })).toBeNull();
  });

  it("counts a PR as merged when the session saw it merge after its details were read", async () => {
    const conversationId = "s-close-merged-later";
    const url = "https://github.example.com/acme/repo/pull/7";
    knownPullRequests.facts = {
      linked: [
        {
          url,
          host: "github.example.com",
          repository: "acme/repo",
          number: 7,
          title: "Change 7",
          relationship: "created",
          state: "MERGED",
          state_checked_at: Date.UTC(2026, 0, 1, 10, 5) / 1000,
        } as PullRequestAssociation,
      ],
      details: new Map([
        [url, { url, number: 7, title: "Change 7", state: "OPEN", is_draft: false } as PullRequest],
      ]),
      detailsUpdatedAt: new Map([[url, Date.UTC(2026, 0, 1, 10, 0)]]),
    };
    renderPanels([{ conversationId }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "pull", url, view: "summary" } }, { opener: "user" });
      await store.open({ place: { kind: "agents" } }, { opener: "user" });
    });

    await userEvent.click(screen.getByRole("button", { name: "All tabs" }));
    const pulls = await screen.findByRole("group", { name: /^Pull requests 1/ });
    expect(within(pulls).getByRole("option", { name: /#7 Change 7/ })).toHaveTextContent("Merged");
    await userEvent.click(screen.getByRole("button", { name: "Close merged pull request tabs" }));
    await waitFor(() =>
      expect(store.tabs().some((tab) => "place" in tab && tab.place.kind === "pull")).toBe(false),
    );
  });
});

describe("a pull request tab's label", () => {
  const url = "https://github.example.com/acme/repo/pull/12";
  const title = "Show who wrote each comment";
  const newPageRoute: PullRequestPageRoute = {
    route: "server",
    key: "server:s",
    served: new Set(),
  };

  /** The new pull request page's read of `url` in `conversationId`, as its query caches it. */
  function newPageReads(conversationId: string) {
    act(() => {
      queryClient.setQueryData(
        pullRequestRecordKey("pr-page-github-info", url, sessionRecordOwner(conversationId)),
        { object: "session.github.info", available: true, pr: { url, number: 12, title } },
      );
    });
  }

  async function openPullRequestTab(conversationId: string) {
    renderPanels([{ conversationId }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "pull", url, view: "summary" } }, { opener: "user" });
    });
  }

  it("is the PR's title once the new page reads it, and its number until then", async () => {
    pullRequestPage.v2 = true;
    pullRequestPage.route = newPageRoute;
    await openPullRequestTab("s-pull-title");
    expect(await screen.findByRole("tab", { name: /^Pull request #12/ })).toBeInTheDocument();

    // The PR isn't linked to the session: only the new page's own read knows its title.
    newPageReads("s-pull-title");
    const tab = await screen.findByRole("tab", { name: new RegExp(`^${title}`) });
    expect(tab).not.toHaveTextContent("#12");
  });

  it.each([
    { case: "with Pull Requests v2 off", v2: false, route: newPageRoute },
    { case: "on a host the new page can't read through", v2: true, route: null },
    { case: "while the page's route is still asked", v2: true, route: "loading" as const },
  ])("keeps its number on the classic pull request page $case", async ({ v2, route }) => {
    pullRequestPage.v2 = v2;
    pullRequestPage.route = route;
    await openPullRequestTab("s-pull-title-classic");
    newPageReads("s-pull-title-classic");
    expect(await screen.findByRole("tab", { name: /^Pull request #12/ })).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: new RegExp(`^${title}`) })).toBeNull();
  });
});

describe("a browser tab's label", () => {
  afterEach(() => {
    delete (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop;
  });

  it("follows its page's live title", async () => {
    let urlChanged:
      ((page: { conversationId: string; url: string; title: string }) => void) | null = null;
    (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = {
      onBrowserUrlChanged: (callback: typeof urlChanged) => {
        urlChanged = callback;
        return () => {};
      },
      browserHasView: async () => ({ exists: false }),
    };
    renderPanels([{ conversationId: "conv_a" }]);
    await waitFor(() => expect(sessionsWithWorkspaceRows()).toEqual(["conv_a"]));
    act(pressNewBrowser);
    await waitFor(() => expect(browserTabCount("conv_a")).toBe(1));
    const tab = workspaceTabsSession("conv_a").store.selectedTab()!;
    const viewKey = tab.binding?.kind === "browser-view" ? tab.binding.viewKey : "";
    await waitFor(() => expect(urlChanged).not.toBeNull());

    act(() =>
      urlChanged!({
        conversationId: browserViewId("conv_a", viewKey),
        url: "https://example.com/docs",
        title: "Example docs",
      }),
    );
    expect(await screen.findByRole("tab", { name: /Example docs/ })).toBeInTheDocument();
  });
});

describe("WorkspaceTabsPanel warm-switch mask", () => {
  it("parks rail focus on the placeholder while masked and restores it when the mask lifts", () => {
    const { rerender } = renderPanels([{ conversationId: "conv_a", open: true }]);
    const rail = document.querySelector<HTMLElement>('aside[aria-label="Workspace"]')!;
    const inner = rail.querySelector<HTMLElement>("[data-workspace-panel-inner]")!;
    const parked = rail.querySelector<HTMLElement>("button") ?? rail;
    act(() => parked.focus());
    expect(document.activeElement).toBe(parked);

    rerender([{ conversationId: "conv_a", open: true, masked: true }]);

    expect(inner).toHaveClass("[content-visibility:hidden]");
    const placeholder = screen.getByText("Loading workspace…").parentElement!;
    expect(document.activeElement).toBe(placeholder);

    rerender([{ conversationId: "conv_a", open: true, masked: false }]);

    expect(inner).not.toHaveClass("[content-visibility:hidden]");
    expect(screen.queryByText("Loading workspace…")).toBeNull();
    // Focus went back into the rail rather than falling to the page body.
    expect(rail.contains(document.activeElement)).toBe(true);
    expect(document.activeElement).not.toBe(document.body);
  });
});

const PANE_AGENT_KEY = "terminal:terminal_claude_main";

/** The runner lists shells `ids`, running, with a complete answer. */
async function listRunningShells(ids: readonly string[]) {
  const { useTerminals } = await import("@/hooks/useTerminals");
  vi.mocked(useTerminals).mockReturnValue({
    terminals: ids.map((id) => ({ id, name: "zsh", session: id, running: true })),
    isLoading: false,
    isFetching: false,
    listCompleteAt: 1,
    error: null,
  } as unknown as ReturnType<typeof useTerminals>);
}

describe("dragging a tab onto the session's panes", () => {
  const SPLIT: TerminalGroup = {
    id: "g_drag",
    split: {
      layout: { axis: "columns", ratio: 0.5, children: ["terminal:a", "terminal:b"] },
      focusedKey: "terminal:b",
    },
  };
  const ENTRY_WIDTH = 80;
  const entries = () => [...document.querySelectorAll<HTMLElement>("[data-tab-strip-entry]")];
  const centerOf = (entry: HTMLElement) => ({
    clientX: entries().indexOf(entry) * ENTRY_WIDTH + ENTRY_WIDTH / 2,
    clientY: 12,
  });
  const roots: HTMLElement[] = [];

  beforeEach(() => {
    panesGate.shown = true;
    // jsdom has no layout: the strip's entries sit in a row for the drag's collisions.
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (
      this: Element,
    ) {
      const index = entries().indexOf(this as HTMLElement);
      return index < 0
        ? new DOMRect(0, 0, 0, 0)
        : new DOMRect(index * ENTRY_WIDTH, 0, ENTRY_WIDTH, 24);
    });
  });
  afterEach(() => {
    for (const root of roots.splice(0)) root.remove();
  });

  /** The session's panes, to the right of the strip. */
  function panesRoot(conversationId: string, box: DOMRect) {
    const root = document.body.appendChild(document.createElement("div"));
    root.dataset.splitPanes = conversationId;
    root.getBoundingClientRect = () => box;
    roots.push(root);
    return root;
  }

  /** A session with a Diffs tab and a split of shells a and b, shown as one strip entry. */
  async function openWithSplit(conversationId: string, endShell = vi.fn(async () => true)) {
    await listRunningShells(["a", "b"]);
    updateTerminalGroups(conversationId, () => [SPLIT]);
    renderPanels([
      {
        conversationId,
        appPaneAgentKey: PANE_AGENT_KEY,
        terminalKeys: ["terminal:a", "terminal:b"],
        endShell,
        permissionLevel: LEVEL_OWNER,
      },
    ]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
      await store.open({ place: { kind: "terminal", key: "terminal:a" } }, { opener: "user" });
      await store.open({ place: { kind: "terminal", key: "terminal:b" } }, { opener: "user" });
    });
    await waitFor(() => expect(entries()).toHaveLength(2));
    return store;
  }

  function pickUp(entry: HTMLElement) {
    const start = centerOf(entry);
    fireEvent.mouseDown(entry.querySelector('[role="tab"]')!, { button: 0, ...start });
    fireEvent.mouseMove(document, { clientX: start.clientX + 10, clientY: 12 });
  }
  const moveTo = async (point: { clientX: number; clientY: number }) =>
    act(async () => {
      fireEvent.pointerMove(window, point);
      fireEvent.mouseMove(document, point);
    });
  const release = async (point: { clientX: number; clientY: number }) =>
    act(async () => {
      fireEvent.mouseUp(document, point);
    });
  const splitEntry = () => entries().find((entry) => /\+1/.test(entry.textContent ?? ""))!;

  it("drags the split's focused shell onto the panes, leaving the other shell in the sidebar", async () => {
    const conversationId = "s-drag-split-to-pane";
    const endShell = vi.fn(async () => true);
    await openWithSplit(conversationId, endShell);
    panesRoot(conversationId, new DOMRect(1000, 0, 1000, 500));
    pickUp(splitEntry());
    const overPanes = { clientX: 1950, clientY: 250 };
    await moveTo(overPanes);
    await release(overPanes);

    expect(readPaneSplit(conversationId)).toEqual({
      layout: { axis: "columns", ratio: 0.5, children: [PANE_AGENT_KEY, "terminal:b"] },
      focusedKey: "terminal:b",
    });
    expect(endShell).not.toHaveBeenCalled();
    // The main view shows b now: the split's entry goes, and a stays in the sidebar on its own.
    renderHook(() => usePublishMainTerminalKeys(conversationId, [PANE_AGENT_KEY, "terminal:b"]));
    await waitFor(() =>
      expect(entries().some((entry) => /\+1/.test(entry.textContent ?? ""))).toBe(false),
    );
    expect(entries()).toHaveLength(2);
    const shellTabs = workspaceTabsSession(conversationId)
      .store.tabs()
      .flatMap((tab) => ("place" in tab && tab.place.kind === "terminal" ? [tab.place.key] : []));
    expect(shellTabs).toEqual(["terminal:a", "terminal:b"]);
  });

  it("drops a shell dragged onto the panes on the side its preview shows, near a diagonal", async () => {
    const conversationId = "s-drag-shell-keeps-preview-side";
    await openWithSplit(conversationId);
    // The agent's pane alone, tall: 1000 wide and 1600 high.
    panesRoot(conversationId, new DOMRect(1000, 0, 1000, 1600));
    pickUp(splitEntry());
    // Half across and two thirds down: Bottom.
    await moveTo({ clientX: 1500, clientY: 1056 });
    // Just past the diagonal toward the right: the preview keeps Bottom, and so does the drop.
    const nearDiagonal = { clientX: 1700, clientY: 1088 };
    await moveTo(nearDiagonal);
    await release(nearDiagonal);

    expect(readPaneSplit(conversationId)).toEqual({
      layout: { axis: "rows", ratio: 0.5, children: [PANE_AGENT_KEY, "terminal:b"] },
      focusedKey: "terminal:b",
    });
  });

  it("stops following the pointer and lets the frames go when the strip unmounts mid-drag", async () => {
    const conversationId = "s-drag-unmount";
    await listRunningShells(["a", "b"]);
    updateTerminalGroups(conversationId, () => [SPLIT]);
    const view = renderPanels([
      {
        conversationId,
        appPaneAgentKey: PANE_AGENT_KEY,
        terminalKeys: ["terminal:a", "terminal:b"],
        permissionLevel: LEVEL_OWNER,
      },
    ]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    panesRoot(conversationId, new DOMRect(1000, 0, 1000, 500));
    const preview = renderHook(() => usePendingAppPaneDrop(conversationId));
    const removed = vi.spyOn(window, "removeEventListener");
    pickUp(entries()[0]!);
    const overPanes = { clientX: 1950, clientY: 250 };
    await moveTo(overPanes);
    expect(preview.result.current).not.toBeNull();
    expect(paneDividerDrag.dragging()).toBe(true);

    // The sidebar goes mid-drag, as on a session switch: dnd-kit reports no end.
    act(() => view.rerender([]));
    expect(removed).toHaveBeenCalledWith("pointermove", expect.any(Function), true);
    expect(paneDividerDrag.dragging()).toBe(false);
    expect(preview.result.current).toBeNull();
    // A later move reaches nothing that's gone.
    await moveTo({ clientX: 1900, clientY: 200 });
    expect(paneDividerDrag.dragging()).toBe(false);
    expect(preview.result.current).toBeNull();
  });

  it("lets the frames go and takes the preview down once the panes can't take a tab mid-drag", async () => {
    const conversationId = "s-drag-key-gone";
    await listRunningShells(["a", "b"]);
    updateTerminalGroups(conversationId, () => [SPLIT]);
    const withPanes = {
      conversationId,
      appPaneAgentKey: PANE_AGENT_KEY as string | null,
      terminalKeys: ["terminal:a", "terminal:b"],
      permissionLevel: LEVEL_OWNER,
    };
    const view = renderPanels([withPanes]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    panesRoot(conversationId, new DOMRect(1000, 0, 1000, 500));
    const preview = renderHook(() => usePendingAppPaneDrop(conversationId));
    pickUp(entries()[0]!);
    await moveTo({ clientX: 1950, clientY: 250 });
    expect(paneDividerDrag.dragging()).toBe(true);

    // The agent's pane goes, so the strip's drag can't land on the panes any more.
    act(() => view.rerender([{ ...withPanes, appPaneAgentKey: null }]));
    expect(paneDividerDrag.dragging()).toBe(false);
    expect(preview.result.current).toBeNull();
    await moveTo({ clientX: 1900, clientY: 200 });
    expect(paneDividerDrag.dragging()).toBe(false);
    expect(preview.result.current).toBeNull();
  });

  /** Shows `tabId` as a pane beside the agent's, its body in a host of its own. */
  function showAsPane(conversationId: string, tabId: string) {
    const host = document.body.appendChild(document.createElement("div"));
    roots.push(host);
    act(() => {
      openTabAsPane(conversationId, tabId, { agentKey: PANE_AGENT_KEY });
      setAppPaneHost(conversationId, tabId, host);
    });
  }

  it("detaches a browser tab's page while its pane is hidden, as behind a maximized pane", async () => {
    const conversationId = "s-browser-pane-hidden";
    renderPanels([{ conversationId, appPaneAgentKey: PANE_AGENT_KEY }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "web", url: "https://example.com" } }, { opener: "user" });
    });
    const tabId = store.snapshot().selectedTabId!;
    showAsPane(conversationId, tabId);
    const page = await screen.findByTestId("browser-pane-stub");
    // On screen beside the chat, though the sidebar shows another tab.
    expect(page).toHaveAttribute("data-active", "true");

    act(() => setAppPaneHidden(conversationId, tabId, true));
    expect(page).toHaveAttribute("data-active", "false");

    act(() => setAppPaneHidden(conversationId, tabId, false));
    expect(page).toHaveAttribute("data-active", "true");
  });

  it("reorders the strip by a drag while another tab shows as a pane", async () => {
    const conversationId = "s-drag-reorder-with-pane";
    renderPanels([
      { conversationId, appPaneAgentKey: PANE_AGENT_KEY, permissionLevel: LEVEL_OWNER },
    ]);
    const { store } = workspaceTabsSession(conversationId);
    const ids: Record<string, string> = {};
    await act(async () => {
      for (const kind of ["changes", "pulls", "files"] as const) {
        // oxlint-disable-next-line no-await-in-loop -- each tab opens after the one before
        const opened = await store.open(
          { place: { kind } },
          { opener: "user", disposition: "new" },
        );
        if (opened.ok) ids[kind] = opened.tabId;
      }
    });
    showAsPane(conversationId, ids.pulls);
    await waitFor(() => expect(entries()).toHaveLength(2));
    const [diffs, files] = entries();
    pickUp(files!);
    const overDiffs = centerOf(diffs!);
    await moveTo(overDiffs);
    await release(overDiffs);
    // Files moves before Diffs; the pane's tab keeps its place in the order.
    expect(store.tabs().map((tab) => tab.id)).toEqual([ids.files, ids.pulls, ids.changes]);
  });

  it("moves a tab past a sidebar split from its menu while another tab shows as a pane", async () => {
    const conversationId = "s-move-split-with-pane";
    const store = await openWithSplit(conversationId);
    let pullsTab = "";
    await act(async () => {
      const opened = await store.open(
        { place: { kind: "pulls" } },
        { opener: "user", disposition: "new" },
      );
      if (opened.ok) pullsTab = opened.tabId;
    });
    showAsPane(conversationId, pullsTab);
    const [diffsTab, shellA, shellB] = store.tabs().map((tab) => tab.id);
    await waitFor(() => expect(entries()).toHaveLength(2));
    fireEvent.contextMenu(entries()[0]!);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Move right" }));
    // Diffs moves past the split as one entry; the pane's tab keeps its place.
    expect(store.tabs().map((tab) => tab.id)).toEqual([shellA, shellB, diffsTab, pullsTab]);
  });

  it("keeps a tab dragged inside a maximized sidebar out of the panes it covers", async () => {
    const conversationId = "s-drag-maximized";
    renderPanels([
      {
        conversationId,
        appPaneAgentKey: PANE_AGENT_KEY,
        permissionLevel: LEVEL_OWNER,
        maximized: true,
      },
    ]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
      await store.open({ place: { kind: "files" } }, { opener: "user", disposition: "new" });
    });
    // The main view's panes lie under the maximized sidebar, across the whole window.
    panesRoot(conversationId, new DOMRect(0, 0, 2000, 1000));
    const preview = renderHook(() => usePendingAppPaneDrop(conversationId));
    const [diffs, files] = entries();
    pickUp(diffs!);
    const overSidebarContent = { clientX: 1500, clientY: 600 };
    await moveTo(overSidebarContent);
    expect(preview.result.current).toBeNull();
    expect(paneDividerDrag.dragging()).toBe(false);
    await release(overSidebarContent);
    expect(readPaneSplit(conversationId)).toBeUndefined();
    // The strip still reorders.
    const before = store.tabs().map((tab) => tab.id);
    pickUp(files!);
    const overDiffs = centerOf(diffs!);
    await moveTo(overDiffs);
    await release(overDiffs);
    expect(store.tabs().map((tab) => tab.id)).toEqual([before[1], before[0]]);
  });

  it("measures and previews a dropped tab in the main view's split only", async () => {
    const conversationId = "s-drag-one-drop-target";
    const store = await openWithSplit(conversationId);
    // The sidebar shows its split of shells a and b.
    act(() => void store.select(store.tabs()[2]!.id));
    await waitFor(() =>
      expect(screen.getAllByTestId("terminal-view-stub").length).toBeGreaterThan(0),
    );
    const main = panesRoot(conversationId, new DOMRect(1000, 0, 1000, 500));
    expect(document.querySelectorAll(`[data-split-panes="${conversationId}"]`)).toEqual(
      expect.objectContaining({ length: 1 }),
    );
    expect(document.querySelector(`[data-split-panes="${conversationId}"]`)).toBe(main);
    const preview = renderHook(() => usePendingAppPaneDrop(conversationId));
    const [diffs] = entries();
    pickUp(diffs!);
    const overPanes = { clientX: 1950, clientY: 250 };
    await moveTo(overPanes);
    expect(preview.result.current).toMatchObject({ targetKey: PANE_AGENT_KEY, side: "right" });
    // Nothing in the sidebar draws it.
    expect(document.querySelector("aside [data-pane-drop]")).toBeNull();
    await release(overPanes);
    expect(readPaneSplit(conversationId)?.layout).toMatchObject({
      axis: "columns",
      children: [PANE_AGENT_KEY, expect.stringMatching(/^app:/)],
    });
  });

  it("puts a tab back when Escape cancels its drag over the panes", async () => {
    const conversationId = "s-drag-escape";
    const store = await openWithSplit(conversationId);
    const tabsBefore = store.tabs().map((tab) => tab.id);
    panesRoot(conversationId, new DOMRect(1000, 0, 1000, 500));
    const preview = renderHook(() => usePendingAppPaneDrop(conversationId));
    const [diffs] = entries();
    pickUp(diffs!);
    const overPanes = { clientX: 1950, clientY: 250 };
    await moveTo(overPanes);
    // Mid-drag, the preview shows and frames stop taking the pointer.
    expect(preview.result.current).toMatchObject({ targetKey: PANE_AGENT_KEY, side: "right" });
    expect(paneDividerDrag.dragging()).toBe(true);

    await act(async () => {
      fireEvent.keyDown(document, { key: "Escape", code: "Escape" });
    });
    expect(preview.result.current).toBeNull();
    expect(paneDividerDrag.dragging()).toBe(false);
    // The release that follows drops nothing.
    await release(overPanes);
    expect(readPaneSplit(conversationId)).toBeUndefined();
    expect(store.tabs().map((tab) => tab.id)).toEqual(tabsBefore);
    expect(screen.getByRole("tab", { name: /^Diffs/ })).toBeVisible();
  });
});

describe("a tab shown as a pane", () => {
  const AGENT_KEY = PANE_AGENT_KEY;
  const hosts: HTMLElement[] = [];
  const newHost = () => {
    const host = document.body.appendChild(document.createElement("div"));
    hosts.push(host);
    return host;
  };
  beforeEach(() => {
    panesGate.shown = true;
  });
  afterEach(() => {
    for (const host of hosts.splice(0)) host.remove();
  });

  it("leaves the strip's width to the tabs it shows, so closing the pane doesn't widen them", async () => {
    const conversationId = "s-app-pane-width";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
      await store.open({ place: { kind: "pulls" } }, { opener: "user", disposition: "new" });
    });
    const shownCount = () => screen.getAllByRole("tab").length;
    const before = stripWidthCounts.latest;
    expect(before).toBe(shownCount());
    const paneTab = store.snapshot().selectedTabId!;
    act(() => {
      openTabAsPane(conversationId, paneTab, { agentKey: AGENT_KEY });
      setAppPaneHost(conversationId, paneTab, newHost());
    });
    expect(screen.queryAllByRole("tab")).toHaveLength(before - 1);
    expect(stripWidthCounts.latest).toBe(before - 1);
    // Closing the pane's tab leaves the strip's tabs as they were.
    await act(async () => {
      await store.close(paneTab);
    });
    expect(stripWidthCounts.latest).toBe(before - 1);
  });

  it.each([false, true])(
    "returns a pane's tab to its tool with a persistent strip set to %s",
    async (persistent) => {
      const conversationId = "s-app-pane";
      renderPanels([
        {
          conversationId,
          appPaneAgentKey: AGENT_KEY,
          toolStripHost: persistent ? newHost() : null,
        },
      ]);
      const session = workspaceTabsSession(conversationId);
      await act(async () => {
        await session.store.open({ place: { kind: "changes" } }, { opener: "user" });
      });
      const tabId = session.store.snapshot().selectedTabId!;
      act(() => void openTabAsPane(conversationId, tabId, { agentKey: AGENT_KEY }));
      const host = newHost();
      act(() => setAppPaneHost(conversationId, tabId, host));
      expect(screen.queryByRole("tab", { name: /^Diffs/ })).toBeNull();
      expect(host.querySelector(`[data-workspace-tab-panel="${tabId}"]`)).toBeTruthy();

      act(() => setAppPaneHost(conversationId, tabId, null));
      if (persistent) {
        await userEvent.click(screen.getByRole("button", { name: "Diffs" }));
      }
      expect(screen.getByRole("tab", { name: /^Diffs/ })).toBeVisible();
      expect(host.querySelector(`[data-workspace-tab-panel="${tabId}"]`)).toBeNull();
    },
  );

  it("leaves a New tab behind when the sidebar's last tab becomes a pane, without the keyboard", async () => {
    const conversationId = "s-app-pane-last-tab";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY }]);
    const session = workspaceTabsSession(conversationId);
    await act(async () => {
      await session.store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    const tabId = session.store.snapshot().selectedTabId!;
    const outside = newHost().appendChild(document.createElement("button"));
    outside.focus();
    act(() => {
      openTabAsPane(conversationId, tabId, { agentKey: AGENT_KEY });
      setAppPaneHost(conversationId, tabId, newHost());
    });
    // The sidebar isn't left blank: a New tab opens there, and the Diffs pane stays put.
    await waitFor(() => expect(screen.getByRole("tab", { name: /^New tab/ })).toBeVisible());
    expect(screen.queryByRole("tab", { name: /^Diffs/ })).toBeNull();
    expect(
      session.store.tabs().map((tab) => ("place" in tab ? tab.place.kind : "unknown")),
    ).toEqual(["changes", "new"]);
    expect(document.activeElement).toBe(outside);
    // Only one: the sidebar shows a tab again, so nothing more opens.
    await act(async () => {});
    expect(session.store.tabs()).toHaveLength(2);
    // It's the sidebar's only tab, so it offers no close or dismiss that would just reopen it.
    expect(screen.queryByRole("button", { name: /^Close New tab/ })).toBeNull();
    const field = screen.getByRole("combobox");
    act(() => {
      field.focus();
    });
    fireEvent.keyDown(field, { key: "Escape", code: "Escape" });
    expect(session.store.tabs()).toHaveLength(2);
    act(() => setAppPaneHost(conversationId, tabId, null));
  });

  it("lets a tab opened from ⌘K or a link take the placeholder's place while a tab is a pane", async () => {
    const conversationId = "s-app-pane-placeholder-replaced";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    const diffs = store.snapshot().selectedTabId!;
    act(() => {
      openTabAsPane(conversationId, diffs, { agentKey: AGENT_KEY });
      setAppPaneHost(conversationId, diffs, newHost());
    });
    await waitFor(() => expect(screen.getByRole("tab", { name: /^New tab/ })).toBeVisible());

    // Files opens as ⌘K's Show Files or a chat link opens it: in the placeholder's place.
    await act(async () => {
      await store.open({ place: { kind: "files" } }, { opener: "user" });
    });
    expect(store.tabs().map((tab) => ("place" in tab ? tab.place.kind : "unknown"))).toEqual([
      "changes",
      "files",
    ]);
    expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual([
      expect.stringMatching(/^Files/),
    ]);
  });

  /** The session's split as another window writes it: this window's pane beside `foreignKey`. */
  function syncSplitFromAnotherWindow(conversationId: string, ownTab: string, foreignKey: string) {
    const layout = {
      axis: "columns",
      ratio: 0.5,
      children: [
        { axis: "columns", ratio: 0.5, children: [AGENT_KEY, `app:${ownTab}`] },
        foreignKey,
      ],
    };
    const newValue = JSON.stringify({
      sessions: { [conversationId]: { layout, focusedKey: foreignKey } },
    });
    window.localStorage.setItem(PANE_SPLITS_KEY, newValue);
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: PANE_SPLITS_KEY, newValue }));
    });
  }

  async function withOwnPane(conversationId: string) {
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
      await store.open({ place: { kind: "files" } }, { opener: "user", disposition: "new" });
    });
    const diffs = store.tabs()[0]!.id;
    act(() => void openTabAsPane(conversationId, diffs, { agentKey: AGENT_KEY }));
    return { store, diffs };
  }
  const paneKeys = (conversationId: string) =>
    terminalLayoutKeys(readPaneSplit(conversationId)!.layout);

  it("keeps a pane another window opened for a tab this window doesn't have, and names it", async () => {
    const conversationId = "s-app-pane-other-window";
    const { store, diffs } = await withOwnPane(conversationId);
    const titles = renderHook(() => useAppPaneTitles(conversationId));
    // Another window of the session shows its own tab as a pane; the split syncs here.
    syncSplitFromAnotherWindow(conversationId, diffs, "app:tab-from-another-window");
    await act(async () => {});
    expect(paneKeys(conversationId)).toContain("app:tab-from-another-window");
    expect(titles.result.current.get("tab-from-another-window")?.label).toBe(
      "This tab is in another window",
    );
    // Closing this window's own pane tab still takes its pane out, and leaves the other.
    await act(async () => {
      await store.close(diffs);
    });
    await waitFor(() =>
      expect(paneKeys(conversationId)).toEqual([AGENT_KEY, "app:tab-from-another-window"]),
    );
  });

  it("closes a pane from its pane when this window doesn't have its tab", async () => {
    const conversationId = "s-app-pane-close-unheld";
    const { diffs } = await withOwnPane(conversationId);
    syncSplitFromAnotherWindow(conversationId, diffs, "app:tab-elsewhere");
    await act(async () => {});
    expect(paneKeys(conversationId)).toContain("app:tab-elsewhere");
    act(() => appPaneTabActions(conversationId)!.close("tab-elsewhere"));
    expect(paneKeys(conversationId)).toEqual([AGENT_KEY, `app:${diffs}`]);
  });

  it("takes a closed tab's pane out of the split", async () => {
    const conversationId = "s-app-pane-close";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY }]);
    const session = workspaceTabsSession(conversationId);
    await act(async () => {
      await session.store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    const tabId = session.store.snapshot().selectedTabId!;
    act(() => void openTabAsPane(conversationId, tabId, { agentKey: AGENT_KEY }));
    expect(readPaneSplit(conversationId)).toBeDefined();
    await act(async () => void session.store.close(tabId));
    await waitFor(() => expect(readPaneSplit(conversationId)).toBeUndefined());
  });

  it.each([
    ["chosen on the New tab", "open"],
    ["picked from its Recent rows", "open"],
    ["picked from its Recent rows once closed", "closed"],
  ] as const)("keeps the pane when a New tab shown there becomes Files, %s", async (how, files) => {
    const conversationId = `s-app-pane-fill-${how.replaceAll(" ", "-")}`;
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY }]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "files" } }, { opener: "user" });
      await store.open({ place: { kind: "changes" } }, { opener: "user", disposition: "new" });
    });
    const filesId = store.tabs()[0]!.id;
    if (files === "closed") {
      await act(async () => {
        await store.close(filesId);
      });
    }
    await act(async () => {
      await store.open({ place: { kind: "new" } }, { opener: "user", disposition: "new" });
    });
    const newId = store.snapshot().selectedTabId!;
    act(() => void openTabAsPane(conversationId, newId, { agentKey: AGENT_KEY }));
    let shownId = "";
    act(() => {
      if (how === "chosen on the New tab") {
        shownId = store.fillNewTab(newId, { kind: "files" }) ?? "";
        return;
      }
      const opened = store.openRecent(newId, placeIdentity({ kind: "files" })!);
      shownId = opened.ok ? opened.tabId : "";
    });
    // Picked on the New tab, Files is a fresh tab; a Recent row stands for the open one.
    if (files === "open") expect(shownId).toBe(how === "chosen on the New tab" ? newId : filesId);
    expect(shownId).not.toBe("");
    // The pane shows the tab its New tab became.
    await waitFor(() =>
      expect(readPaneSplit(conversationId)).toEqual({
        layout: { axis: "columns", ratio: 0.5, children: [AGENT_KEY, `app:${shownId}`] },
        focusedKey: `app:${shownId}`,
      }),
    );
  });

  it("shows a running shell in the pane once a New tab shown there becomes that shell", async () => {
    const conversationId = "s-app-pane-fill-shell";
    await listRunningShells(["k"]);
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY, terminalKeys: ["terminal:k"] }]);
    const session = workspaceTabsSession(conversationId);
    await act(async () => {
      await session.store.open({ place: { kind: "files" } }, { opener: "user" });
      await session.store.open({ place: { kind: "new" } }, { opener: "user" });
    });
    const newId = session.store.snapshot().selectedTabId!;
    act(() => void openTabAsPane(conversationId, newId, { agentKey: AGENT_KEY }));
    // Starting a shell on the New tab makes a shell tab: the pane is that shell's own.
    let shellTab: string | null = null;
    act(() => {
      shellTab = session.store.fillNewTab(newId, { kind: "terminal", key: "terminal:k" });
    });
    expect(shellTab).not.toBe(newId);
    await waitFor(() =>
      expect(readPaneSplit(conversationId)).toEqual({
        layout: { axis: "columns", ratio: 0.5, children: [AGENT_KEY, "terminal:k"] },
        focusedKey: "terminal:k",
      }),
    );
  });

  const openMenuOf = (tabName: RegExp) =>
    fireEvent.contextMenu(
      screen.getByRole("tab", { name: tabName }).closest("[data-tab-strip-entry]")!,
    );

  it("opens beside the chat from its menu, then leaves the strip and renders in its pane", async () => {
    const conversationId = "s-open-as-pane";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY, permissionLevel: LEVEL_OWNER }]);
    const session = workspaceTabsSession(conversationId);
    await act(async () => {
      await session.store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    const tabId = session.store.snapshot().selectedTabId!;
    openMenuOf(/^Diffs/);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Move out of sidebar" }));
    expect(readPaneSplit(conversationId)).toEqual({
      layout: { axis: "columns", ratio: 0.5, children: [AGENT_KEY, `app:${tabId}`] },
      focusedKey: `app:${tabId}`,
    });

    // The session's view shows the pane and registers its body: the tab moves there.
    const host = newHost();
    act(() => setAppPaneHost(conversationId, tabId, host));
    expect(screen.queryByRole("tab", { name: /^Diffs/ })).toBeNull();
    expect(host.querySelector(`[data-workspace-tab-panel="${tabId}"]`)).toBeTruthy();
  });

  it("keeps a tab shown as a pane through Close Others, and moves step over it", async () => {
    const conversationId = "s-pane-close-others";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY, permissionLevel: LEVEL_OWNER }]);
    const { store } = workspaceTabsSession(conversationId);
    const ids: Record<string, string> = {};
    await act(async () => {
      for (const kind of ["changes", "pulls", "files"] as const) {
        // oxlint-disable-next-line no-await-in-loop -- each tab opens after the one before
        const opened = await store.open(
          { place: { kind } },
          { opener: "user", disposition: "new" },
        );
        if (opened.ok) ids[kind] = opened.tabId;
      }
    });
    act(() => {
      openTabAsPane(conversationId, ids.pulls, { agentKey: AGENT_KEY });
      setAppPaneHost(conversationId, ids.pulls, newHost());
    });
    const order = () => store.tabs().map((tab) => tab.id);
    expect(order()).toEqual([ids.changes, ids.pulls, ids.files]);

    // Move left from Files' menu passes the pane's tab: Files lands before Diffs.
    openMenuOf(/^Files/);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Move left" }));
    expect(order()).toEqual([ids.files, ids.changes, ids.pulls]);

    // Close Others from Files' menu closes Diffs and keeps the pane's tab and its pane.
    openMenuOf(/^Files/);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
    await waitFor(() => expect(order()).toEqual([ids.files, ids.pulls]));
    expect(readPaneSplit(conversationId)?.layout).toEqual({
      axis: "columns",
      ratio: 0.5,
      children: [AGENT_KEY, `app:${ids.pulls}`],
    });
  });

  it("gives the keyboard's commands to one Files view: the focused pane's, else the sidebar's", async () => {
    const conversationId = "s-pane-keyboard-owner";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY, permissionLevel: LEVEL_OWNER }]);
    const { store } = workspaceTabsSession(conversationId);
    let fileTab = "";
    await act(async () => {
      const opened = await store.open(
        { place: { kind: "files", path: "src/a.ts" } },
        { opener: "user", disposition: "new" },
      );
      if (opened.ok) fileTab = opened.tabId;
      await store.open({ place: { kind: "files" } }, { opener: "user", disposition: "new" });
    });
    const host = newHost();
    act(() => {
      openTabAsPane(conversationId, fileTab, { agentKey: AGENT_KEY });
      setAppPaneHost(conversationId, fileTab, host);
    });
    const sidebarFiles = () => placeViews.latest.get("files:")!;
    const paneFile = () => placeViews.latest.get("files:src/a.ts")!;
    // Both show, but only the sidebar's selected Files view takes the keyboard's commands.
    await waitFor(() => expect(paneFile().active).toBe(true));
    expect(sidebarFiles().active).toBe(true);
    expect(sidebarFiles().keyboardTarget).toBe(true);
    expect(paneFile().keyboardTarget).toBe(false);

    // Focus moves into the pane: its view takes them instead.
    const inPane = host.appendChild(document.createElement("button"));
    act(() => inPane.focus());
    expect(paneFile().keyboardTarget).toBe(true);
    expect(sidebarFiles().keyboardTarget).toBe(false);

    // And back to the sidebar.
    act(() => screen.getByRole("tab", { name: /^Files/ }).focus());
    expect(sidebarFiles().keyboardTarget).toBe(true);
    expect(paneFile().keyboardTarget).toBe(false);
  });

  it("gives a tab shown as a pane again no keyboard commands until focus moves into it", async () => {
    const conversationId = "s-pane-keyboard-reopen";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY, permissionLevel: LEVEL_OWNER }]);
    const { store } = workspaceTabsSession(conversationId);
    let fileTab = "";
    await act(async () => {
      const opened = await store.open(
        { place: { kind: "files", path: "src/a.ts" } },
        { opener: "user", disposition: "new" },
      );
      if (opened.ok) fileTab = opened.tabId;
      await store.open({ place: { kind: "files" } }, { opener: "user", disposition: "new" });
    });
    act(() => void openTabAsPane(conversationId, fileTab, { agentKey: AGENT_KEY }));
    const host = newHost();
    act(() => setAppPaneHost(conversationId, fileTab, host));
    const inPane = host.appendChild(document.createElement("button"));
    act(() => inPane.focus());
    const sidebarFiles = () => placeViews.latest.get("files:")!;
    const paneFile = () => placeViews.latest.get("files:src/a.ts")!;
    expect(paneFile().keyboardTarget).toBe(true);

    // Its pane closes with focus still inside, then the tab shows as a pane again.
    act(() => setAppPaneHost(conversationId, fileTab, null));
    act(() => setAppPaneHost(conversationId, fileTab, newHost()));
    await waitFor(() => expect(paneFile().active).toBe(true));
    expect(paneFile().keyboardTarget).toBe(false);
    expect(sidebarFiles().keyboardTarget).toBe(true);
  });

  it("keeps the focused pane's commands while ⌘K or a menu takes focus", async () => {
    const conversationId = "s-pane-keyboard-palette";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY, permissionLevel: LEVEL_OWNER }]);
    const { store } = workspaceTabsSession(conversationId);
    let fileTab = "";
    await act(async () => {
      const opened = await store.open(
        { place: { kind: "files", path: "src/a.ts" } },
        { opener: "user", disposition: "new" },
      );
      if (opened.ok) fileTab = opened.tabId;
      await store.open({ place: { kind: "files" } }, { opener: "user", disposition: "new" });
    });
    const host = newHost();
    act(() => {
      openTabAsPane(conversationId, fileTab, { agentKey: AGENT_KEY });
      setAppPaneHost(conversationId, fileTab, host);
    });
    const sidebarFiles = () => placeViews.latest.get("files:")!;
    const paneFile = () => placeViews.latest.get("files:src/a.ts")!;
    const inPane = host.appendChild(document.createElement("button"));
    act(() => inPane.focus());
    expect(paneFile().keyboardTarget).toBe(true);

    // ⌘K opens over everything and takes focus; the pane still owns what it lists.
    for (const role of ["dialog", "menu"]) {
      const layer = newHost();
      layer.setAttribute("role", role);
      layer.setAttribute("data-state", "open");
      const input = layer.appendChild(document.createElement("input"));
      act(() => input.focus());
      expect(paneFile().keyboardTarget).toBe(true);
      expect(sidebarFiles().keyboardTarget).toBe(false);
      // It closes, returning focus to the pane.
      act(() => {
        layer.remove();
        inPane.focus();
      });
      expect(paneFile().keyboardTarget).toBe(true);
    }

    // A Select opened from ⌘K lists its options outside the dialog; the pane keeps them still.
    const palette = newHost();
    palette.setAttribute("role", "dialog");
    palette.setAttribute("data-state", "open");
    const trigger = palette.appendChild(document.createElement("button"));
    trigger.setAttribute("aria-expanded", "true");
    trigger.setAttribute("aria-controls", "palette-select");
    const list = newHost();
    list.setAttribute("role", "listbox");
    list.id = "palette-select";
    const option = list.appendChild(document.createElement("div"));
    option.setAttribute("role", "option");
    option.tabIndex = -1;
    act(() => trigger.focus());
    act(() => option.focus());
    expect(paneFile().keyboardTarget).toBe(true);
    act(() => trigger.focus());
    expect(paneFile().keyboardTarget).toBe(true);
    act(() => {
      palette.remove();
      list.remove();
      inPane.focus();
    });
    expect(paneFile().keyboardTarget).toBe(true);

    // Focus moving into the sidebar itself still hands its tab the commands.
    act(() => screen.getByRole("tab", { name: /^Files/ }).focus());
    expect(sidebarFiles().keyboardTarget).toBe(true);
    expect(paneFile().keyboardTarget).toBe(false);
  });

  it("leaves a sidebar pull request its own keys only while no pane has focus", async () => {
    const conversationId = "s-pane-pull-keys";
    renderPanels([
      {
        conversationId,
        appPaneAgentKey: AGENT_KEY,
        permissionLevel: LEVEL_OWNER,
        showGithubTab: true,
      },
    ]);
    const { store } = workspaceTabsSession(conversationId);
    let fileTab = "";
    await act(async () => {
      const opened = await store.open(
        { place: { kind: "files", path: "src/a.ts" } },
        { opener: "user", disposition: "new" },
      );
      if (opened.ok) fileTab = opened.tabId;
      await store.open({ place: { kind: "pulls" } }, { opener: "user", disposition: "new" });
    });
    const host = newHost();
    act(() => {
      openTabAsPane(conversationId, fileTab, { agentKey: AGENT_KEY });
      setAppPaneHost(conversationId, fileTab, host);
    });
    await waitFor(() => expect(placeViews.latest.get("pulls:")?.active).toBe(true));
    expect(placeViews.owns.get("pulls:")).toBe(true);
    expect(placeViews.owns.get("files:src/a.ts")).toBe(false);

    // With focus in the Files pane, `/` and the stack-step keys aren't the pull request's.
    const inPane = host.appendChild(document.createElement("button"));
    act(() => inPane.focus());
    expect(placeViews.owns.get("pulls:")).toBe(false);
    expect(placeViews.owns.get("files:src/a.ts")).toBe(true);
  });

  it("gives two Diffs views, a pane and the sidebar's, one command each, kept as the other closes", async () => {
    const conversationId = "s-pane-two-diffs";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY, permissionLevel: LEVEL_OWNER }]);
    const { store } = workspaceTabsSession(conversationId);
    let paneTab = "";
    let sidebarTab = "";
    await act(async () => {
      const pane = await store.open(
        { place: { kind: "changes", path: "b.ts", fileTab: true } },
        { opener: "user", disposition: "new" },
      );
      if (pane.ok) paneTab = pane.tabId;
      const sidebar = await store.open(
        { place: { kind: "changes" } },
        { opener: "user", disposition: "new" },
      );
      if (sidebar.ok) sidebarTab = sidebar.tabId;
    });
    const host = newHost();
    act(() => {
      openTabAsPane(conversationId, paneTab, { agentKey: AGENT_KEY });
      setAppPaneHost(conversationId, paneTab, host);
    });
    await waitFor(() => expect(placeViews.latest.get("changes:b.ts")?.active).toBe(true));
    expect(placeViews.latest.get("changes:")?.active).toBe(true);
    const diffsCommands = () =>
      registeredPaletteCommands().filter((command) => command.label === "Stub Diffs Command");
    // The view this run reached: the command must answer each run, not repeat an earlier one.
    const runDiffsCommand = () => {
      const offered = diffsCommands();
      expect(offered).toHaveLength(1);
      const before = placeViews.ran.length;
      act(() => void offered[0].run());
      expect(placeViews.ran).toHaveLength(before + 1);
      return placeViews.ran.at(-1);
    };

    // The sidebar's Diffs view owns the command until focus moves into the pane's.
    expect(runDiffsCommand()).toBe("changes:");
    const inPane = host.appendChild(document.createElement("button"));
    act(() => inPane.focus());
    expect(runDiffsCommand()).toBe("changes:b.ts");

    // Closing the sidebar's Diffs tab leaves the pane's command in place.
    await act(async () => void (await store.close(sidebarTab)));
    await waitFor(() => expect(store.findTab(sidebarTab)).toBeUndefined());
    expect(runDiffsCommand()).toBe("changes:b.ts");
  });

  it("opens the selected tab as a pane from ⌘K, through the same command", async () => {
    const conversationId = "s-open-as-pane-palette";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY, permissionLevel: LEVEL_OWNER }]);
    const session = workspaceTabsSession(conversationId);
    await act(async () => {
      await session.store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    const tabId = session.store.snapshot().selectedTabId!;
    const command = registeredPaletteCommands().find(
      (each) => each.id === `workspace:${conversationId}:tab-action:open-as-pane`,
    );
    expect(command?.label).toBe("Move workspace tab out of sidebar");
    expect(isCommandAvailable(command!.availability)).toBe(true);
    act(() => command!.run());
    expect(readPaneSplit(conversationId)?.layout).toEqual({
      axis: "columns",
      ratio: 0.5,
      children: [AGENT_KEY, `app:${tabId}`],
    });
  });

  it.each([
    ["the session's view can't split", { panes: false, agentKey: AGENT_KEY }],
    ["the panes can split but the session has no agent's pane", { panes: true, agentKey: null }],
  ] as const)("offers no Move out of sidebar where %s", async (_case, { panes, agentKey }) => {
    panesGate.shown = panes;
    const conversationId = `s-no-open-as-pane-${String(panes)}`;
    renderPanels([{ conversationId, appPaneAgentKey: agentKey, permissionLevel: LEVEL_OWNER }]);
    const session = workspaceTabsSession(conversationId);
    await act(async () => {
      await session.store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    openMenuOf(/^Diffs/);
    expect((await screen.findAllByRole("menuitem", { name: /^Close/ })).length).toBeGreaterThan(0);
    expect(screen.queryByRole("menuitem", { name: "Move out of sidebar" })).toBeNull();
    expect(
      registeredPaletteCommands().some((each) => each.id.endsWith("tab-action:open-as-pane")),
    ).toBe(false);
  });

  it("opens a shell tab beside the chat from its menu, as the same running shell", async () => {
    const conversationId = "s-shell-open-as-pane";
    await listRunningShells(["a"]);
    const endShell = vi.fn(async () => true);
    renderPanels([
      {
        conversationId,
        appPaneAgentKey: AGENT_KEY,
        terminalKeys: ["terminal:a"],
        permissionLevel: LEVEL_OWNER,
        endShell,
      },
    ]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "terminal", key: "terminal:a" } }, { opener: "user" });
    });
    openMenuOf(/zsh/);
    const open = await screen.findByRole("menuitem", { name: "Move out of sidebar" });
    expect(open).not.toHaveAttribute("data-disabled");
    fireEvent.click(open);
    expect(readPaneSplit(conversationId)).toEqual({
      layout: { axis: "columns", ratio: 0.5, children: [AGENT_KEY, "terminal:a"] },
      focusedKey: "terminal:a",
    });
    expect(endShell).not.toHaveBeenCalled();
  });

  it("offers Move out of sidebar, disabled, for a shell tab whose shell has ended", async () => {
    const conversationId = "s-ended-shell-open-as-pane";
    await listRunningShells([]);
    renderPanels([
      {
        conversationId,
        appPaneAgentKey: AGENT_KEY,
        terminalKeys: [],
        permissionLevel: LEVEL_OWNER,
      },
    ]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "terminal", key: "terminal:a" } }, { opener: "user" });
    });
    fireEvent.contextMenu(screen.getAllByRole("tab")[0]!.closest("[data-tab-strip-entry]")!);
    const item = await screen.findByRole("menuitem", { name: "Move out of sidebar" });
    expect(item).toHaveAttribute("data-disabled");
    // The menu says why, as ⌘K does.
    expect(item).toHaveAccessibleDescription("This shell has ended.");
    expect(readPaneSplit(conversationId)).toBeUndefined();
  });

  it("offers Move out of sidebar, disabled and saying why, where the split has no room left", async () => {
    const conversationId = "s-no-room-open-as-pane";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY, permissionLevel: LEVEL_OWNER }]);
    // The split holds two panes, and its size rule has room for no more.
    const split: TerminalLayout = {
      axis: "columns",
      ratio: 0.5,
      children: [AGENT_KEY, "terminal:x"],
    };
    updatePaneSplit(conversationId, () => ({ layout: split, focusedKey: "terminal:x" }));
    const sizing: PaneSizing = {
      fits: (layout) => terminalLayoutKeys(layout).length <= 2,
      keeps: (_before, after) => terminalLayoutKeys(after).length <= 2,
      toward: (_target, from) => from,
      refusal: () => "No room for another column.",
    };
    const unregister = registerSplitSizing(mainSplitTarget(conversationId).id, () => sizing);
    onTestFinished(unregister);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    openMenuOf(/^Diffs/);
    const item = await screen.findByRole("menuitem", { name: "Move out of sidebar" });
    expect(item).toHaveAttribute("data-disabled");
    expect(item).toHaveAccessibleDescription("No room for another column.");
    expect(readPaneSplit(conversationId)?.layout).toEqual(split);
  });

  it("says why a sidebar split's focused shell can't open as a pane, in the split's menu", async () => {
    const conversationId = "s-split-open-as-pane-refused";
    await listRunningShells(["a", "b", "x"]);
    // The session's split holds two panes, and its size rule has room for no more.
    const mainLayout: TerminalLayout = {
      axis: "columns",
      ratio: 0.5,
      children: [AGENT_KEY, "terminal:x"],
    };
    updatePaneSplit(conversationId, () => ({ layout: mainLayout, focusedKey: "terminal:x" }));
    const sizing: PaneSizing = {
      fits: (layout) => terminalLayoutKeys(layout).length <= 2,
      keeps: (_before, after) => terminalLayoutKeys(after).length <= 2,
      toward: (_target, from) => from,
      refusal: () => "No room for another column.",
    };
    onTestFinished(registerSplitSizing(mainSplitTarget(conversationId).id, () => sizing));
    updateTerminalGroups(conversationId, () => [
      {
        id: "g_refused",
        split: {
          layout: { axis: "columns", ratio: 0.5, children: ["terminal:a", "terminal:b"] },
          focusedKey: "terminal:b",
        },
      },
    ]);
    renderPanels([
      {
        conversationId,
        appPaneAgentKey: AGENT_KEY,
        terminalKeys: ["terminal:a", "terminal:b"],
        permissionLevel: LEVEL_OWNER,
      },
    ]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "terminal", key: "terminal:a" } }, { opener: "user" });
      await store.open({ place: { kind: "terminal", key: "terminal:b" } }, { opener: "user" });
    });
    const splitEntry = await waitFor(() => {
      const entry = [...document.querySelectorAll<HTMLElement>("[data-tab-strip-entry]")].find(
        (candidate) => /\+1/.test(candidate.textContent ?? ""),
      );
      expect(entry).toBeDefined();
      return entry!;
    });
    fireEvent.contextMenu(splitEntry);
    const item = await screen.findByRole("menuitem", { name: "Move out of sidebar" });
    expect(item).toHaveAttribute("data-disabled");
    expect(item).toHaveAccessibleDescription("No room for another column.");
    expect(readPaneSplit(conversationId)?.layout).toEqual(mainLayout);
  });

  it("opens a sidebar split's focused shell as a pane from the split's menu", async () => {
    const conversationId = "s-split-open-as-pane";
    await listRunningShells(["a", "b"]);
    updateTerminalGroups(conversationId, () => [
      {
        id: "g_ab",
        split: {
          layout: { axis: "columns", ratio: 0.5, children: ["terminal:a", "terminal:b"] },
          focusedKey: "terminal:b",
        },
      },
    ]);
    renderPanels([
      {
        conversationId,
        appPaneAgentKey: AGENT_KEY,
        terminalKeys: ["terminal:a", "terminal:b"],
        permissionLevel: LEVEL_OWNER,
      },
    ]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "terminal", key: "terminal:a" } }, { opener: "user" });
      await store.open({ place: { kind: "terminal", key: "terminal:b" } }, { opener: "user" });
    });
    await waitFor(() => expect(screen.getAllByRole("tab")).toHaveLength(1));
    openMenuOf(/\+1/);
    expect(await screen.findByRole("menuitem", { name: "Close split" })).toBeVisible();
    fireEvent.click(screen.getByRole("menuitem", { name: "Move out of sidebar" }));
    expect(readPaneSplit(conversationId)?.layout).toEqual({
      axis: "columns",
      ratio: 0.5,
      children: [AGENT_KEY, "terminal:b"],
    });
    updateTerminalGroups(conversationId, () => []);
  });

  /** One shell tab, shown as a pane of a split the main view shows. */
  async function loneShellAsPane(conversationId: string) {
    await listRunningShells(["a"]);
    const endShell = vi.fn(async () => true);
    renderPanels([
      {
        conversationId,
        appPaneAgentKey: AGENT_KEY,
        terminalKeys: ["terminal:a"],
        permissionLevel: LEVEL_OWNER,
        endShell,
      },
    ]);
    const { store } = workspaceTabsSession(conversationId);
    await act(async () => {
      await store.open({ place: { kind: "terminal", key: "terminal:a" } }, { opener: "user" });
    });
    expect(screen.getByRole("tab", { name: /zsh/ })).toBeVisible();
    act(() =>
      updatePaneSplit(conversationId, () => ({
        layout: { axis: "columns", ratio: 0.5, children: [AGENT_KEY, "terminal:a"] },
        focusedKey: "terminal:a",
      })),
    );
    renderHook(() => usePublishMainTerminalKeys(conversationId, [AGENT_KEY, "terminal:a"]));
    // The sidebar keeps a New tab in the shell's place.
    await waitFor(() =>
      expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual([
        expect.stringMatching(/^New tab/),
      ]),
    );
    return { endShell };
  }

  it("shows no shell, and no tab command, for a lone shell tab while it's a pane", async () => {
    const conversationId = "s-lone-shell-pane";
    const { endShell } = await loneShellAsPane(conversationId);

    // The sidebar shows no shell for it, and doesn't say where it is: it's in front of the user.
    expect(screen.queryByTestId("terminal-view-stub")).toBeNull();
    expect(screen.queryByText("This shell is open in the Terminal view.")).toBeNull();
    // Nor do ⌘K's tab commands act on it, or list it: they act on the sidebar's New tab.
    const closeTab = registeredPaletteCommands().find(
      (command) => command.id === `workspace:${conversationId}:tab-action:close-tab`,
    );
    expect(closeTab).toBeDefined();
    act(() => closeTab!.run());
    expect(endShell).not.toHaveBeenCalled();
    expect(listedPaletteCommands().filter((command) => command.label.includes("zsh"))).toEqual([]);
  });

  it("leaves a lone shell tab out of All tabs while it's a pane", async () => {
    await loneShellAsPane("s-lone-shell-search");

    await userEvent.click(screen.getByRole("button", { name: "All tabs" }));
    // The New tab it left behind is listed; the shell, a pane now, isn't.
    const options = screen.getAllByRole("option").map((option) => option.textContent ?? "");
    expect(options.some((text) => text.startsWith("New tab"))).toBe(true);
    expect(options.filter((text) => text.includes("zsh"))).toEqual([]);
  });

  it("moves a pane's tab back to the strip, selected, and closes it from the pane", async () => {
    const conversationId = "s-app-pane-actions";
    renderPanels([{ conversationId, appPaneAgentKey: AGENT_KEY }]);
    const session = workspaceTabsSession(conversationId);
    await act(async () => {
      await session.store.open({ place: { kind: "changes" } }, { opener: "user" });
      await session.store.open({ place: { kind: "files" } }, { opener: "user" });
    });
    const [diffsId, filesId] = session.store.tabs().map((tab) => tab.id);
    act(() => void openTabAsPane(conversationId, diffsId!, { agentKey: AGENT_KEY }));
    act(() => setAppPaneHost(conversationId, diffsId!, newHost()));
    expect(session.store.snapshot().selectedTabId).toBe(filesId);

    act(() => appPaneTabActions(conversationId)!.moveToSidebar(diffsId!));
    expect(readPaneSplit(conversationId)).toBeUndefined();
    expect(session.store.snapshot().selectedTabId).toBe(diffsId);
    // Its pane goes from the view, and the strip shows the tab again, selected.
    act(() => setAppPaneHost(conversationId, diffsId!, null));
    const returned = screen.getByRole("tab", { name: /^Diffs/ });
    expect(returned).toBeVisible();
    expect(returned).toHaveAttribute("aria-selected", "true");

    act(() => void openTabAsPane(conversationId, filesId!, { agentKey: AGENT_KEY }));
    act(() => appPaneTabActions(conversationId)!.close(filesId!));
    await waitFor(() => expect(session.store.findTab(filesId!)).toBeUndefined());
  });
});

describe("a draft side chat on a native fork", () => {
  let restore: Pick<
    ReturnType<typeof useChatStore.getState>,
    "sessionHarness" | "boundAgentId" | "send"
  >;
  beforeEach(() => {
    const { sessionHarness, boundAgentId, send } = useChatStore.getState();
    restore = { sessionHarness, boundAgentId, send };
    useChatStore.setState({
      sessionHarness: "codex-native",
      boundAgentId: "agent_x",
      send: vi.fn(() => Promise.resolve()),
      awaitingSideChatDrafts: [],
    });
  });
  afterEach(() => {
    useChatStore.setState({ ...restore, sideChatToOpen: null, awaitingSideChatDrafts: [] });
  });

  /** Open a draft side chat and send its first message, which then waits for Codex's fork. */
  async function sendFromDraft(sessionId: string) {
    renderPanels([{ conversationId: sessionId }]);
    act(() => useChatStore.getState().openSideChatWithDraft("pending:one", "", sessionId));
    fireEvent.click(await screen.findByRole("button", { name: "Start side chat" }));
    await waitFor(() => expect(useChatStore.getState().send).toHaveBeenCalled());
  }

  it("still takes its fork when the sidebar remounts during the fork", async () => {
    await sendFromDraft("s-side-chat");
    cleanup();
    renderPanels([{ conversationId: "s-side-chat" }]);

    act(() => {
      useChatStore.setState({
        sideChatToOpen: { childId: "conv_fork", parentId: "s-side-chat" },
      });
    });

    const chats = workspaceTabsSession("s-side-chat")
      .store.tabs()
      .filter((tab) => "place" in tab && tab.place.kind === "chat");
    expect(chats).toHaveLength(1);
    expect(screen.getByTestId("side-chat-pane-stub")).toHaveTextContent("conv_fork");
  });

  it("stops waiting for its fork once its tab closes", async () => {
    await sendFromDraft("s-side-chat-closed");
    expect(useChatStore.getState().awaitingSideChatDrafts).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: /^Close .*side chat$/i }));

    await waitFor(() => expect(useChatStore.getState().awaitingSideChatDrafts).toEqual([]));
  });
});

describe("the Chrome browser tab", () => {
  let sessionCount = 0;
  let sessionId = "";
  const store = () => workspaceTabsSession(sessionId).store;
  const chromeRecords = () =>
    store()
      .tabs()
      .filter((tab) => "place" in tab && tab.place.kind === "chrome");
  const hostTab = (id: string, title: string): ChromeBrowserTab => ({
    id,
    title,
    url: `https://example.com/${id}`,
  });
  const ONE = hostTab("one", "First page");
  const TWO = hostTab("two", "Second page");
  const hostState = (
    tabs: ChromeBrowserTab[],
    shown: string | null = tabs[0]?.id ?? null,
    opened: Record<string, string> = {},
  ) => ({
    type: "state",
    url: tabs.find((tab) => tab.id === shown)?.url ?? "",
    title: tabs.find((tab) => tab.id === shown)?.title ?? "",
    can_go_back: false,
    can_go_forward: false,
    loading: false,
    tab_id: shown,
    tabs,
    opened_requests: opened,
    failed_requests: [],
  });
  /** The pane's connection to the host: the latest one. */
  const socket = () => FakeChromeWebSocket.instances.at(-1)!;
  const sockets = () => FakeChromeWebSocket.instances.length;
  /** How many of the pane's connections the host has answered. */
  let answered = 0;
  /** The host's first messages on a connection; an older host can't open or close tabs. */
  const connect = async (state: object, tabControls = true) => {
    answered = sockets();
    await act(async () => {
      socket().receiveJson(state);
      socket().receiveJson({
        type: "ready",
        read_only: false,
        ...(tabControls ? { tab_controls: true, tab_requests: true } : {}),
      });
    });
  };
  /** Wait for the pane's next connection, then answer it with the host's tabs. */
  const connectNext = async (tabs: ChromeBrowserTab[], shown = tabs[0]?.id ?? null) => {
    await waitFor(() => expect(sockets()).toBeGreaterThan(answered));
    await connect(hostState(tabs, shown));
  };
  const hostSays = (...state: Parameters<typeof hostState>) =>
    act(async () => socket().receiveJson(hostState(...state)));
  const sent = (type: string) =>
    FakeChromeWebSocket.instances.flatMap((each) => each.sentOfType(type));
  const renderChrome = (overrides: Partial<PanelOverrides> = {}) =>
    renderPanels([{ conversationId: sessionId, showChromeBrowser: true, ...overrides }]);
  const chooseChrome = async () =>
    userEvent.click(await screen.findByRole("option", { name: /^Chrome browser/ }));
  /** Show the Chrome browser from the New tab page, answering with the host's tabs. */
  const startChrome = async (tabs: ChromeBrowserTab[], shown = tabs[0]?.id ?? null) => {
    await chooseChrome();
    await connectNext(tabs, shown);
  };
  /** Ask the host for another tab from a New tab page; it opens `tab`, shown. */
  const openAnother = async (tabs: ChromeBrowserTab[], tab: ChromeBrowserTab) => {
    act(() => void openWorkspaceNewTab(sessionId));
    await chooseChrome();
    // Its pane connects again, now shown.
    await connectNext(tabs);
    await waitFor(() => expect(sent("new_tab")).toHaveLength(1));
    const [request] = sent("new_tab");
    await hostSays([...tabs, tab], tab.id, { [String(request.request_id)]: tab.id });
  };
  /** Forget everything in memory, as a reload does; what was saved stays. */
  const reload = (view: ReturnType<typeof renderPanels>) => {
    view.rerender([]);
    resetWorkspaceTabsSessionsForTests();
    resetChromeBrowserTabsForTests();
    view.rerender([{ conversationId: sessionId, showChromeBrowser: true }]);
  };
  const isSelected = (name: string) =>
    expect(screen.getByRole("tab", { name })).toHaveAttribute("aria-selected", "true");
  /** A desktop app whose menu commands the returned function sends. */
  const stubDesktop = () => {
    type CommandListener = (event: { command: string; browserViewId: string | null }) => void;
    let sendCommand: CommandListener = () => {};
    Object.assign(window, {
      omnigentDesktop: {
        kind: "electron",
        onDesktopCommand: (callback: CommandListener) => {
          sendCommand = callback;
          return () => {};
        },
        setDesktopCommandState: () => {},
      },
    });
    onTestFinished(() => {
      resetDesktopCommandsForTests();
      Reflect.deleteProperty(window, "omnigentDesktop");
    });
    return (command: string) => act(() => sendCommand({ command, browserViewId: null }));
  };
  /** Paint a frame of the page, with the stage box Draw needs, and open Draw on it. */
  const openDraw = async () => {
    vi.stubGlobal(
      "createImageBitmap",
      vi.fn(async () => ({ width: 1280, height: 800, close: vi.fn() })),
    );
    const box = { left: 10, top: 20, width: 640, height: 400 } as DOMRect;
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(
      new Proxy({}, { get: () => vi.fn() }) as unknown as CanvasRenderingContext2D,
    );
    vi.spyOn(HTMLCanvasElement.prototype, "getBoundingClientRect").mockReturnValue(box);
    vi.spyOn(HTMLDivElement.prototype, "getBoundingClientRect").mockReturnValue(box);
    await act(async () => socket().receive(chromeFrame(1, 1280, 800)));
    await userEvent.click(await screen.findByRole("button", { name: "Draw on the page" }));
    await waitFor(() => expect(isChromeBrowserDrawing(sessionId)).toBe(true));
  };
  const savedChrome = {
    id: "saved-chrome",
    place: { kind: "chrome" as const },
    binding: { kind: "chrome" as const },
    openedBy: "user" as const,
  };
  const saveWithChrome = () =>
    saveWorkspaceTabsSession(sessionId, {
      tabs: [{ id: "saved-files", place: { kind: "files" }, openedBy: "user" }, savedChrome],
      selectedTabId: savedChrome.id,
      timeline: [{ tabId: savedChrome.id, place: savedChrome.place }],
      cursor: 0,
      closed: [],
    });

  const openFilesBehind = () =>
    act(async () => {
      await store().open(
        { place: { kind: "files" } },
        { opener: "user", disposition: "background" },
      );
    });
  const closeOthersFromFiles = async () => {
    if (!screen.queryByRole("tab", { name: /^Files/ })) await openFilesBehind();
    fireEvent.contextMenu(
      screen.getByRole("tab", { name: /^Files/ }).closest("[data-tab-strip-entry]")!,
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
  };
  const reopenClosedTab = () =>
    act(() =>
      registeredPaletteCommands()
        .find((command) => command.label === "Reopen closed workspace tab")!
        .run(),
    );

  // Server info is read once and cached, so it's faked before any test renders.
  beforeAll(async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ features: { chrome_browser: true } }))),
    );
    await resolveServerInfo();
    vi.unstubAllGlobals();
  });

  beforeEach(() => {
    sessionId = `chrome-${++sessionCount}`;
    queryClient.setQueryData(["session", sessionId], { id: sessionId, sideChatAllowed: true });
    FakeChromeWebSocket.instances = [];
    answered = 0;
    vi.stubGlobal("WebSocket", FakeChromeWebSocket);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    resetChromeBrowserTabsForTests();
    resetDesignTools();
    takeChromeBrowserLink(sessionId);
  });

  it.each([
    ["the server doesn't offer it", false, true],
    ["the viewer isn't the session's owner, as an admin", true, false],
  ])("offers no Chrome browser where %s", async (_, showChromeBrowser, owner) => {
    queryClient.setQueryData(["session", sessionId], { id: sessionId, sideChatAllowed: owner });
    renderChrome({ showChromeBrowser, permissionLevel: LEVEL_OWNER });
    expect(await screen.findByRole("option", { name: /^Browser/ })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /^Chrome browser/ })).toBeNull();
    expect(
      registeredPaletteCommands().some(
        (command) => command.label === "Open a new Chrome browser tab",
      ),
    ).toBe(false);
  });

  it("shows each host tab as a strip tab of one Chrome tab, picking it on the host", async () => {
    renderChrome();
    await startChrome([ONE]);
    expect(chromeRecords()).toEqual([expect.objectContaining({ place: { kind: "chrome" } })]);
    // The New tab page gave way to it.
    expect(store().tabs()).toHaveLength(1);
    isSelected("First page");

    await openAnother([ONE], TWO);
    expect(store().tabs()).toHaveLength(1);
    isSelected("Second page");
    expect(stripWidthCounts.latest).toBe(2);

    await userEvent.click(screen.getByRole("tab", { name: "First page" }));
    expect(sent("select_tab").at(-1)).toEqual({ type: "select_tab", id: "one" });
    isSelected("First page");
  });

  it("closes a host tab from its strip tab, and the last one closes Chrome with nothing to reopen", async () => {
    renderChrome();
    await startChrome([ONE, TWO]);
    await userEvent.click(screen.getByRole("button", { name: "Close Second page" }));
    expect(sent("close_tab")).toEqual([{ type: "close_tab", id: "two" }]);
    await hostSays([ONE]);
    expect(screen.queryByRole("tab", { name: "Second page" })).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Close First page" }));
    expect(sent("close_tab").at(-1)).toEqual({ type: "close_tab", id: "one" });
    // Chrome shows a blank tab in place of its last: the browser closed.
    await hostSays([hostTab("blank", "New Tab")]);
    expect(chromeRecords()).toEqual([]);
    expect(screen.queryByRole("tab", { name: "New Tab" })).toBeNull();
    expect(store().snapshot().canReopen).toBe(false);
  });

  it("drops a saved Chrome tab whose browser closed elsewhere once access is known", () => {
    saveWithChrome();
    writeSessionWorkspaceState(sessionId, { chromeBrowserOpen: false });
    const view = renderChrome({ showChromeBrowser: false, chromeBrowserPending: true });
    expect(chromeRecords()).toHaveLength(1);
    view.rerender([{ conversationId: sessionId, showChromeBrowser: true }]);
    expect(chromeRecords()).toEqual([]);
    expect(store().selectedTab()?.place).toEqual({ kind: "files" });
    expect(store().snapshot().canReopen).toBe(false);
    expect(sockets()).toBe(0);
  });

  it("hides the Chrome tab while access is lost, then shows it again", async () => {
    const view = renderChrome();
    await startChrome([ONE]);
    const record = chromeRecords()[0].id;
    view.rerender([{ conversationId: sessionId, showChromeBrowser: false }]);
    expect(screen.queryByRole("tab", { name: "First page" })).toBeNull();
    // Nothing else could show, so a New tab does; the Chrome tab stays saved.
    await waitFor(() => expect(store().selectedTab()?.place).toEqual({ kind: "new" }));
    expect(store().findTab(record)).toBeDefined();

    view.rerender([{ conversationId: sessionId, showChromeBrowser: true }]);
    expect(await screen.findByRole("tab", { name: "First page" })).toBeInTheDocument();
    expect(chromeRecords().map((tab) => tab.id)).toEqual([record]);
  });

  it("closes as one tab with Close other tabs, hiding Chrome, and Reopen shows it again", async () => {
    renderChrome();
    await startChrome([ONE, TWO]);
    await closeOthersFromFiles();
    await waitFor(() => expect(chromeRecords()).toEqual([]));
    expect(sent("close_tab")).toEqual([]);

    act(() => void store().reopenClosed());
    await connectNext([ONE, TWO]);
    isSelected("First page");
    expect(screen.getByRole("tab", { name: "Second page" })).toBeInTheDocument();
  });

  it("steps through the host tabs with Next and Previous tab", async () => {
    const send = stubDesktop();
    renderChrome();
    await startChrome([ONE, TWO]);
    await act(async () => {
      await store().open({ place: { kind: "files" } }, { opener: "user", disposition: "new" });
    });
    send("previous-tab");
    isSelected("Second page");
    await connectNext([ONE, TWO]);
    await waitFor(() =>
      expect(sent("select_tab").at(-1)).toEqual({ type: "select_tab", id: "two" }),
    );
    await hostSays([ONE, TWO], "two");
    send("previous-tab");
    isSelected("First page");
    expect(sent("select_tab").at(-1)).toEqual({ type: "select_tab", id: "one" });
    send("next-tab");
    send("next-tab");
    expect(store().selectedTab()?.place).toEqual({ kind: "files" });
  });

  it("keeps one Chrome browser tab for a host that can't open tabs, across a reload", async () => {
    const view = renderChrome();
    await chooseChrome();
    await waitFor(() => expect(sockets()).toBe(1));
    await connect(hostState([ONE]), false);
    isSelected("Chrome browser");
    expect(chromeRecords()).toHaveLength(1);

    reload(view);
    isSelected("Chrome browser");
    await waitFor(() => expect(sockets()).toBeGreaterThan(answered));
    await connect(hostState([ONE]), false);
    expect(chromeRecords()).toHaveLength(1);
    expect(sent("new_tab")).toEqual([]);
  });

  it("keeps the Chrome tab and the host tab it showed across a reload", async () => {
    const view = renderChrome();
    await startChrome([ONE, TWO], "two");
    const record = chromeRecords()[0].id;
    reload(view);
    isSelected("Second page");
    expect(chromeRecords().map((tab) => tab.id)).toEqual([record]);
    expect(store().selectedTabId()).toBe(record);
  });

  it("opens a link in a new Chrome tab, showing the Chrome browser first", async () => {
    renderChrome();
    let handled = false;
    act(() => {
      handled = openLinkInChromeBrowser(sessionId, "https://example.com/linked");
    });
    expect(handled).toBe(true);
    await connectNext([ONE]);
    const [request] = sent("new_tab");
    expect(request).toMatchObject({ url: "https://example.com/linked" });
    const linked = hostTab("linked", "Linked page");
    await hostSays([ONE, linked], "linked", { [String(request.request_id)]: "linked" });
    isSelected("Linked page");
    expect(chromeRecords()).toHaveLength(1);
  });

  it("keeps Chrome open for a link sent while its last tab is closing", async () => {
    renderChrome();
    await startChrome([ONE]);
    await userEvent.click(screen.getByRole("button", { name: "Close First page" }));
    expect(sent("close_tab")).toEqual([{ type: "close_tab", id: "one" }]);
    act(() => void openLinkInChromeBrowser(sessionId, "https://example.com/linked"));
    await waitFor(() => expect(sent("new_tab")).toHaveLength(1));
    const [request] = sent("new_tab");

    // The host closes the last tab, showing a blank one in its place, then opens the link's.
    const blank = hostTab("blank", "New Tab");
    await hostSays([blank], "blank");
    const linked = hostTab("linked", "Linked page");
    await hostSays([blank, linked], "linked", { [String(request.request_id)]: "linked" });
    isSelected("Linked page");
    expect(chromeRecords()).toHaveLength(1);
    expect(readSessionWorkspaceState(sessionId).chromeBrowserOpen).toBe(true);
  });

  it("passes over the closed Chrome tab for Reopen while access is lost", async () => {
    const view = renderChrome();
    await startChrome([ONE]);
    await closeOthersFromFiles();
    await waitFor(() => expect(chromeRecords()).toEqual([]));

    const reopenAvailable = () =>
      isCommandAvailable(
        registeredPaletteCommands().find(
          (command) => command.label === "Reopen closed workspace tab",
        )?.availability,
      );
    view.rerender([{ conversationId: sessionId, showChromeBrowser: false }]);
    expect(reopenAvailable()).toBe(false);
    reopenClosedTab();
    expect(chromeRecords()).toEqual([]);
    view.rerender([{ conversationId: sessionId, showChromeBrowser: true }]);
    expect(reopenAvailable()).toBe(true);
    reopenClosedTab();
    await connectNext([ONE]);
    isSelected("First page");
  });

  it("brings the Chrome browser back for a Reopen while access loads after a reload", async () => {
    const view = renderChrome();
    await startChrome([ONE]);
    await closeOthersFromFiles();
    await waitFor(() => expect(chromeRecords()).toEqual([]));

    view.rerender([]);
    resetWorkspaceTabsSessionsForTests();
    resetChromeBrowserTabsForTests();
    view.rerender([
      { conversationId: sessionId, showChromeBrowser: false, chromeBrowserPending: true },
    ]);
    reopenClosedTab();
    expect(chromeRecords()).toHaveLength(1);
    view.rerender([{ conversationId: sessionId, showChromeBrowser: true }]);
    await connectNext([ONE]);
    isSelected("First page");
  });

  it("returns focus to the strip after a keyboard close of a Chrome tab", async () => {
    renderChrome();
    await startChrome([ONE, TWO]);
    act(() => screen.getByRole("tab", { name: "First page" }).focus());
    pressCloseTab();
    expect(sent("close_tab")).toEqual([{ type: "close_tab", id: "one" }]);
    await waitFor(() => expect(screen.getByRole("tab", { name: "Second page" })).toHaveFocus());
  });

  it("shows another tab in place of a hidden Chrome tab that Back lands on, keeping Forward", async () => {
    const view = renderChrome();
    const openNew = (place: WorkspacePlace) =>
      act(async () => {
        await store().open({ place }, { opener: "user", disposition: "new" });
      });
    await openNew({ kind: "files" });
    act(() => void openWorkspaceNewTab(sessionId));
    await startChrome([ONE]);
    await openNew({ kind: "tasks" });
    view.rerender([{ conversationId: sessionId, showChromeBrowser: false }]);

    await act(async () => void (await store().go("back")));
    await waitFor(() => expect(store().selectedTab()?.place.kind).not.toBe("chrome"));
    expect(screen.queryByRole("tab", { name: "First page" })).toBeNull();
    await act(async () => void (await store().go("forward")));
    expect(store().selectedTab()?.place).toEqual({ kind: "tasks" });
  });

  it("offers Move and Close other tabs by the Chrome tab, not by its host tabs", async () => {
    renderChrome();
    await startChrome([ONE, TWO]);
    const availableNow = (label: string) =>
      isCommandAvailable(
        registeredPaletteCommands().find((command) => command.label === label)?.availability,
      );
    const labels = [
      "Move workspace tab left",
      "Move workspace tab right",
      "Close other workspace tabs",
    ];
    expect(labels.map(availableNow)).toEqual([false, false, false]);

    await act(async () => {
      await store().open(
        { place: { kind: "files" } },
        { opener: "user", disposition: "background", position: "end" },
      );
    });
    await userEvent.click(screen.getByRole("tab", { name: "Second page" }));
    expect(labels.map(availableNow)).toEqual([false, true, true]);

    // Move right takes the whole Chrome tab past Files, its host tabs as they were.
    act(() =>
      registeredPaletteCommands()
        .find((command) => command.label === "Move workspace tab right")!
        .run(),
    );
    const stripNames = () => screen.getAllByRole("tab").map((tab) => tab.textContent);
    await waitFor(() => expect(stripNames()).toEqual(["Files", "First page", "Second page"]));
    isSelected("Second page");
  });

  it.each([
    ["Chrome is the default browser", true],
    ["the embedded Browser is unavailable", false],
  ])(
    "opens a new Chrome tab from the desktop's New Browser Tab where %s",
    async (_, showBrowserTab) => {
      const send = stubDesktop();
      if (showBrowserTab) writeDefaultBrowser("chrome");
      renderChrome({ showBrowserTab });
      await startChrome([ONE]);
      send("new-browser-tab");
      await waitFor(() => expect(sent("new_tab")).toHaveLength(1));
      const [request] = sent("new_tab");
      await hostSays([ONE, TWO], "two", { [String(request.request_id)]: "two" });
      isSelected("Second page");
      expect(chromeRecords()).toHaveLength(1);
      expect(browserTabCount(sessionId)).toBe(0);
    },
  );

  it("holds the Chrome tab on screen while Draw is open", async () => {
    renderChrome();
    await startChrome([ONE, TWO]);
    await openDraw();
    const picks = sent("select_tab").length;
    await userEvent.click(screen.getByRole("tab", { name: "Second page" }));
    expect(sent("select_tab")).toHaveLength(picks);
    isSelected("First page");
    expect(screen.queryByRole("button", { name: "Close First page" })).toBeNull();
    const open = registeredPaletteCommands().find(
      (command) => command.label === "Open a new Chrome browser tab",
    );
    expect(open && isCommandAvailable(open.availability)).toBe(false);
  });

  it("keeps the Chrome tab through Close other tabs while Draw is open", async () => {
    renderChrome();
    await startChrome([ONE, TWO]);
    const record = chromeRecords()[0].id;
    await openFilesBehind();
    await openDraw();
    await closeOthersFromFiles();
    // Close other tabs shows Files, which ends Draw as leaving the Chrome tab does.
    await waitFor(() => expect(store().selectedTab()?.place).toEqual({ kind: "files" }));
    expect(chromeRecords().map((tab) => tab.id)).toEqual([record]);
    expect(screen.getByRole("tab", { name: "Second page" })).toBeInTheDocument();
    expect(sent("close_tab")).toEqual([]);
  });
});
