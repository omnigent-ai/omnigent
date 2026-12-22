// The spaces shown beside a session as tabs of its tabs sidebar, with spaces on: the tabs follow
// the session's spaces, requests and links select them and fill the window, and closing one
// hides its space from the session.
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import { createPortal } from "react-dom";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

import {
  beginSpaceOpening,
  requestSpaceRailTab,
  resetSpaceRailRequests,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { useNavigate } from "@/lib/routing";
import { PINNED_WORKSPACE_TABS_STORAGE_KEY } from "@/lib/workspaceTabPreferences";
import { registeredPaletteCommands } from "@/test/paletteCommands";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";
import {
  createSpace,
  getSessionSpaceChoices,
  getSessionSpaces,
  getSpaceShelf,
  linkSpaceToSession,
} from "@/spaces/api/spaceApi";
import type * as SpaceSessionModule from "@/spaces/host/spaceSession";
import { openSpaceSession } from "@/spaces/host/spaceSession";
import { sessionSpacesKey } from "@/spaces/ui/spaceQueries";
import { resetSpaceTabOrders } from "@/spaces/ui/SpaceRailTabs";
import { resetSpaceDrafts } from "@/spaces/ui/spaceDrafts";
import { renderWithSpaces, spaceFixture } from "@/spaces/ui/testUtils";
import type * as UseTerminalsModule from "@/hooks/useTerminals";
import type * as PanesViewGateModule from "../panesViewGate";
import { openTabAsPane, resetAppPanes, setAppPaneHost } from "../appPanes";

import { WorkspaceTabsPanel, type WorkspaceTabsPanelProps } from "./WorkspaceTabsPanel";
import { spaceKeyOfTab } from "./spaceTabs";
import { MAX_WORKSPACE_TABS } from "./workspaceTabsPersistence";
import { resetWorkspaceTabsSessionsForTests, workspaceTabsSession } from "./workspaceTabsSessions";

vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }),
}));
vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  createSpace: vi.fn(),
  getSessionSpaces: vi.fn(),
  getSessionSpaceChoices: vi.fn(),
  getSpaceShelf: vi.fn(),
  linkSpaceToSession: vi.fn(),
}));
vi.mock("@/spaces/host/spaceSession", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceSessionModule>()),
  openSpaceSession: vi.fn(),
}));
// The space itself has its own tests; here it names itself and puts its controls where the
// sidebar tells it.
vi.mock("@/spaces/ui/SpaceView", () => ({
  SpaceView: ({
    space,
    renderToolbar,
    toolbarTarget,
    ticketsActive,
  }: {
    space: { name: string };
    renderToolbar: (commentsButton: ReactNode) => ReactNode;
    toolbarTarget: HTMLElement | null;
    ticketsActive?: boolean;
  }) => {
    const controls = <div data-testid="space-controls">{renderToolbar(null)}</div>;
    return (
      <>
        {toolbarTarget ? createPortal(controls, toolbarTarget) : controls}
        <p data-shown={String(ticketsActive === true)}>shows {space.name}</p>
      </>
    );
  },
}));
vi.mock("@/hooks/useTerminals", async (importOriginal) => ({
  ...(await importOriginal<typeof UseTerminalsModule>()),
  useTerminals: vi.fn(() => ({ terminals: [], isLoading: false, error: null })),
}));
vi.mock("@/components/BrowserPane/BrowserPane", () => ({ BrowserPane: () => null }));
const panesGate = vi.hoisted(() => ({ shown: false }));
vi.mock("../panesViewGate", async (importOriginal) => ({
  ...(await importOriginal<typeof PanesViewGateModule>()),
  usePanesView: () => panesGate.shown,
  usePanesSplitsAllowed: (readOnly: boolean) => panesGate.shown && !readOnly,
}));

const SESSION = "conv_spaces";
const OTHER = "conv_other";
const BOARD = spaceFixture({ id: "board", name: "Board" });
const REPORT = spaceFixture({ id: "report", name: "Report" });
const TRACKER = spaceFixture({ id: "tracker", name: "Incident tracker", published_revision: null });

let shown: SpaceApiModule.Space[] = [];

/** What the server does with a show or hide: the session's spaces after it. */
function applyLink(spaceId: string, show: boolean): SpaceApiModule.Space[] {
  shown = show
    ? [
        ...shown.filter((space) => space.id !== spaceId),
        [BOARD, REPORT, TRACKER].find((space) => space.id === spaceId)!,
      ]
    : shown.filter((space) => space.id !== spaceId);
  return shown;
}

/**
 * Puts back the real read of the session's spaces and the real show and hide, answered over
 * fetch as the server answers them, so their paging and parsing run. Any other request about a
 * session's spaces is refused and kept in `unexpected`; requests about anything else go on out.
 */
async function serveSessionSpacesOverFetch() {
  const actual = await vi.importActual<typeof SpaceApiModule>("@/spaces/api/spaceApi");
  vi.mocked(getSessionSpaces).mockImplementation(actual.getSessionSpaces);
  vi.mocked(linkSpaceToSession).mockImplementation(actual.linkSpaceToSession);
  const sendOnward = globalThis.fetch;
  const linkBodies: unknown[] = [];
  const unexpected: string[] = [];
  const answer = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const request =
      input instanceof Request
        ? new Request(input, init)
        : new Request(new URL(String(input), "http://localhost"), init);
    const { pathname } = new URL(request.url);
    if (request.method === "GET" && pathname === `/v1/spaces/sessions/${SESSION}`)
      return answer({ items: shown });
    const link = /^\/v1\/spaces\/([^/]+)\/sessions\/([^/]+)$/.exec(pathname);
    if (request.method === "PUT" && link !== null && link[2] === SESSION) {
      const body = (await request.json()) as { linked: boolean };
      linkBodies.push(body);
      return answer({ items: applyLink(decodeURIComponent(link[1]!), body.linked) });
    }
    // A caller may swallow a failed request, so the test checks `unexpected` itself.
    if (pathname.startsWith("/v1/spaces/sessions/") || link !== null) {
      unexpected.push(`${request.method} ${pathname}`);
      return answer({ detail: "unexpected request" }, 500);
    }
    return sendOnward(input, init);
  });
  onTestFinished(() => fetchSpy.mockRestore());
  return { linkBodies, unexpected };
}

/** Holds each show or hide until the test answers it, in the order they reach the server. */
function holdLinks() {
  const held: { show: boolean; answer: () => void; refuse: () => void }[] = [];
  vi.mocked(linkSpaceToSession).mockImplementation(
    (spaceId, _sessionId, show) =>
      new Promise((resolve, reject) => {
        held.push({
          show,
          answer: () => resolve(applyLink(spaceId, show)),
          refuse: () => reject(new Error("Request failed (500)")),
        });
      }),
  );
  return held;
}

function panelProps(overrides: Partial<WorkspaceTabsPanelProps> = {}): WorkspaceTabsPanelProps {
  return {
    conversationId: SESSION,
    width: 360,
    handleProps: { tabIndex: 0 },
    showFilesPanel: true,
    showGithubTab: false,
    showBrowserTab: false,
    changedCount: 0,
    changedFiles: [],
    subagentsWorking: 0,
    agentCount: 0,
    rootSessionId: SESSION,
    terminalKeys: [],
    openTerminalTab: vi.fn(),
    confirmCloseShell: vi.fn(async () => true),
    confirmCloseShells: vi.fn(async () => true),
    endShell: vi.fn(async () => true),
    maximized: false,
    onToggleMaximized: vi.fn(),
    permissionLevel: 3,
    filesPanelSort: "alpha",
    onSortChange: vi.fn(),
    filesPanelShowHidden: false,
    onShowHiddenChange: vi.fn(),
    ...overrides,
  };
}

function renderPanel(overrides: Partial<WorkspaceTabsPanelProps> = {}) {
  const props = panelProps(overrides);
  const view = renderWithSpaces(<WorkspaceTabsPanel {...props} />, { path: `/c/${SESSION}` });
  return {
    props,
    queryClient: view.queryClient,
    rerender: (next: Partial<WorkspaceTabsPanelProps>) =>
      view.rerender(<WorkspaceTabsPanel {...props} {...next} />),
  };
}

/** The panel with a window that really fills and gives back the screen, starting full screen. */
function FullScreenPanel(props: WorkspaceTabsPanelProps) {
  const [maximized, setMaximized] = useState(true);
  return (
    <>
      <output aria-label="full screen">{String(maximized)}</output>
      <WorkspaceTabsPanel
        {...props}
        maximized={maximized}
        sidebarOpen={!maximized}
        onOpenSidebar={vi.fn()}
        onToggleMaximized={() => setMaximized((current) => !current)}
      />
    </>
  );
}

function renderFullScreen() {
  const { queryClient } = renderWithSpaces(<FullScreenPanel {...panelProps()} />, {
    path: `/c/${SESSION}`,
  });
  return { queryClient };
}

const fullScreenShown = () => screen.getByLabelText("full screen");

/** Runs ⌘K's Close workspace tab, which the shortcut runs too. */
function closeSelectedTab() {
  const command = registeredPaletteCommands().find(
    (each) => each.id === `workspace:${SESSION}:tab-action:close-tab`,
  );
  expect(command).toBeDefined();
  act(() => command!.run());
}

/** Lets the strip and the spaces code finish what they're doing. */
const settle = () =>
  act(
    () =>
      new Promise<void>((resolve) => {
        setTimeout(resolve, 100);
      }),
  );

/**
 * A tab that fills the strip. Web tabs keep a 200-tab strip cheap to render: file tabs
 * compare each file's name with every other file tab's on each render.
 */
const fillerTab = (index: number) => ({
  place: { kind: "web" as const, url: `https://example.com/page-${index}` },
});

const workspaceTabs = () => screen.getByRole("tablist", { name: "Workspace tabs" });
const spaceTabsInStore = () =>
  workspaceTabsSession(SESSION)
    .store.tabs()
    .filter((tab) => "place" in tab && tab.place.kind === "space");

beforeEach(() => {
  window.localStorage.setItem(PINNED_WORKSPACE_TABS_STORAGE_KEY, "[]");
  shown = [BOARD];
  // Another session shows nothing and can show nothing.
  vi.mocked(getSessionSpaces).mockImplementation(async (sessionId) =>
    sessionId === SESSION ? shown : [],
  );
  vi.mocked(getSessionSpaceChoices).mockImplementation(async (sessionId) =>
    (sessionId === SESSION ? [BOARD, REPORT] : []).map((space) => ({
      ...space,
      shown: shown.some((item) => item.id === space.id),
    })),
  );
  vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: [] } as never);
  vi.mocked(linkSpaceToSession).mockImplementation(async (spaceId, _sessionId, show) =>
    applyLink(spaceId, show),
  );
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  resetWorkspaceTabsSessionsForTests();
  resetSpaceRailRequests();
  resetSpaceTabOrders();
  resetSpaceDrafts();
  resetAppPanes();
  panesGate.shown = false;
  window.localStorage.clear();
});

describe("space tabs in the tabs sidebar", () => {
  it("shows each space shown beside the session as a tab named for it", async () => {
    renderPanel();
    expect(await within(workspaceTabs()).findByRole("tab", { name: /Board/ })).toBeInTheDocument();
    expect(spaceTabsInStore()).toHaveLength(1);
  });

  it("tells the selected space it is hidden while the sidebar is closed, without unmounting it", async () => {
    const { rerender } = renderPanel();
    const space = await screen.findByText("shows Board");
    expect(space).toHaveAttribute("data-shown", "true");

    // A closed sidebar keeps the space running; it only learns it is off screen.
    rerender({ open: false });
    expect(screen.getByText("shows Board")).toBe(space);
    expect(space).toHaveAttribute("data-shown", "false");

    rerender({ open: true });
    expect(space).toHaveAttribute("data-shown", "true");
  });

  it("selects a requested space's tab and fills the window, leaving the left sidebar", async () => {
    const onMaximizeKeepingSidebar = vi.fn();
    const { rerender, props } = renderPanel({ onMaximizeKeepingSidebar });
    await within(workspaceTabs()).findByRole("tab", { name: /Board/ });

    act(() => requestSpaceRailTab(SESSION, "space:board", { maximize: true }));
    await waitFor(() =>
      expect(within(workspaceTabs()).getByRole("tab", { name: /Board/ })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    await waitFor(() => expect(onMaximizeKeepingSidebar).toHaveBeenCalled());

    // Full screen: the strip becomes the space's bar, with its controls and Open session.
    rerender({ maximized: true, sidebarOpen: false, onOpenSidebar: vi.fn() });
    const slot = await screen.findByTestId("space-toolbar-slot");
    expect(within(slot).getByTestId("space-controls")).toBeInTheDocument();
    expect(screen.queryByRole("tablist", { name: "Workspace tabs" })).toBeNull();
    expect(screen.getByRole("button", { name: "Open sidebar" })).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(`/c/${SESSION}?space=board`),
    );
    expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe("board");

    fireEvent.click(screen.getByRole("button", { name: "Open session" }));
    expect(props.onToggleMaximized).toHaveBeenCalled();
  });

  it("keeps the X in a full screen space only under the session tool strip", async () => {
    const onHide = vi.fn();
    const { rerender } = renderPanel({ onHide, onMaximizeKeepingSidebar: vi.fn() });
    await within(workspaceTabs()).findByRole("tab", { name: /Board/ });
    act(() => requestSpaceRailTab(SESSION, "space:board", { maximize: true }));
    await waitFor(() =>
      expect(within(workspaceTabs()).getByRole("tab", { name: /Board/ })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    const fullScreen = { maximized: true, sidebarOpen: false, onOpenSidebar: vi.fn() };
    rerender(fullScreen);
    expect(await screen.findByRole("button", { name: "Open session" })).toBeInTheDocument();
    // Without the strip, the header's toggle beside Share closes the panel.
    expect(screen.queryByRole("button", { name: "Close right panel" })).toBeNull();

    // The strip hides that toggle, so the full screen space keeps its own X.
    const host = document.body.appendChild(document.createElement("div"));
    onTestFinished(() => host.remove());
    rerender({ ...fullScreen, toolStripHost: host });
    fireEvent.click(screen.getByRole("button", { name: "Close right panel" }));
    expect(onHide).toHaveBeenCalledTimes(1);
  });

  it("shows a requested space docked in a narrow window's drawer, which can't fill the window", async () => {
    const onToggleMaximized = vi.fn();
    const onMaximizeKeepingSidebar = vi.fn();
    renderPanel({ placement: "drawer", onToggleMaximized, onMaximizeKeepingSidebar });
    await within(workspaceTabs()).findByRole("tab", { name: /Board/ });
    act(() => requestSpaceRailTab(SESSION, "space:board", { maximize: true }));
    expect(await screen.findByText("shows Board")).toBeInTheDocument();
    expect(within(workspaceTabs()).getByRole("tab", { name: /Board/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(onToggleMaximized).not.toHaveBeenCalled();
    expect(onMaximizeKeepingSidebar).not.toHaveBeenCalled();
    expect(screen.queryByTestId("space-toolbar-slot")).toBeNull();
  });

  it("opens a space named in the URL full screen, as a link or reload does", async () => {
    const onToggleMaximized = vi.fn();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderWithSpaces(<WorkspaceTabsPanel {...panelProps({ onToggleMaximized })} />, {
      queryClient,
      path: `/c/${SESSION}?space=board`,
    });
    await waitFor(() =>
      expect(within(workspaceTabs()).getByRole("tab", { name: /Board/ })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    await waitFor(() => expect(onToggleMaximized).toHaveBeenCalled());
  });

  it("keeps a link's space selected and full screen when it isn't the session's first", async () => {
    shown = [BOARD, REPORT];
    const onToggleMaximized = vi.fn();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderWithSpaces(<WorkspaceTabsPanel {...panelProps({ onToggleMaximized })} />, {
      queryClient,
      path: `/c/${SESSION}?space=report`,
    });
    const tab = (name: RegExp) => within(workspaceTabs()).findByRole("tab", { name });
    await waitFor(async () => expect(await tab(/Report/)).toHaveAttribute("aria-selected", "true"));
    await waitFor(() => expect(onToggleMaximized).toHaveBeenCalled());
    // Once the strip and the spaces code have settled, the link's space is still the one shown.
    await settle();
    expect(await tab(/Report/)).toHaveAttribute("aria-selected", "true");
    expect(await tab(/Board/)).toHaveAttribute("aria-selected", "false");
    expect(screen.getByLabelText("location")).toHaveTextContent(`/c/${SESSION}?space=report`);
    expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe("report");
  });

  it("keeps the viewer's pick of another space after a request for the selected one", async () => {
    shown = [BOARD, REPORT];
    renderPanel();
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(2));
    const { store } = workspaceTabsSession(SESSION);
    const spaceTab = (key: string) =>
      store.tabs().find((each) => "place" in each && spaceKeyOfTab(each) === key)!;
    act(() => store.select(spaceTab("space:board").id));
    // Board asks to be seen while it's already selected; its request stays live for a while.
    act(() => requestSpaceRailTab(SESSION, "space:board", { maximize: false }));
    expect(useSpaceRailRequest.getState().requested).not.toBeNull();
    act(() => store.select(spaceTab("space:report").id));
    // The viewer's pick ends the request, and the pick stays.
    await waitFor(() => expect(useSpaceRailRequest.getState().requested).toBeNull());
    expect(store.selectedTabId()).toBe(spaceTab("space:report").id);
  });

  it("keeps the viewer's pick of another tab right after a link's space shows", async () => {
    shown = [BOARD, REPORT];
    const { store } = workspaceTabsSession(SESSION);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderWithSpaces(<WorkspaceTabsPanel {...panelProps()} />, {
      queryClient,
      path: `/c/${SESSION}?space=report`,
    });
    const tab = (name: RegExp) => within(workspaceTabs()).findByRole("tab", { name });
    await waitFor(async () => expect(await tab(/Report/)).toHaveAttribute("aria-selected", "true"));
    // The link's request is still live while its space shows; the viewer moves to a file.
    expect(useSpaceRailRequest.getState().requested).not.toBeNull();
    await act(() =>
      store.open(
        { place: { kind: "files", path: "notes.md" } },
        { opener: "user", disposition: "background", position: "end" },
      ),
    );
    const files = store.tabs().find((each) => "place" in each && each.place.kind === "files")!;
    act(() => store.select(files.id));
    await settle();
    expect(store.selectedTabId()).toBe(files.id);
  });

  it("fills the window once for a link to a space beside tabs already open", async () => {
    shown = [BOARD, REPORT];
    const { store } = workspaceTabsSession(SESSION);
    await store.open({ place: { kind: "files", path: "notes.md" } }, { opener: "user" });
    const onToggleMaximized = vi.fn();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderWithSpaces(<WorkspaceTabsPanel {...panelProps({ onToggleMaximized })} />, {
      queryClient,
      path: `/c/${SESSION}?space=report`,
    });
    const tab = (name: RegExp) => within(workspaceTabs()).findByRole("tab", { name });
    await waitFor(async () => expect(await tab(/Report/)).toHaveAttribute("aria-selected", "true"));
    await settle();
    // A second toggle would take the window back out of full screen.
    expect(onToggleMaximized).toHaveBeenCalledTimes(1);
  });

  it("keeps the viewer's pick over a link's space whose tab opens later", async () => {
    const held = holdLinks();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderWithSpaces(<WorkspaceTabsPanel {...panelProps()} />, {
      queryClient,
      path: `/c/${SESSION}?space=report`,
    });
    // The link shows the hidden Report first; meanwhile Board's tab took the New tab's place.
    await waitFor(() => expect(held).toHaveLength(1));
    const { store } = workspaceTabsSession(SESSION);
    await act(() =>
      store.open(
        { place: { kind: "files", path: "notes.md" } },
        { opener: "user", disposition: "background", position: "end" },
      ),
    );
    const files = store.tabs().find((each) => "place" in each && each.place.kind === "files")!;
    act(() => store.select(files.id));
    await act(async () => held[0]!.answer());
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(2));
    await settle();
    expect(store.selectedTabId()).toBe(files.id);
    expect(within(workspaceTabs()).getByRole("tab", { name: /Report/ })).toHaveAttribute(
      "aria-selected",
      "false",
    );
  });

  it("keeps a file the viewer opens while a link's space tab is still opening", async () => {
    const held = holdLinks();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderWithSpaces(<WorkspaceTabsPanel {...panelProps()} />, {
      queryClient,
      path: `/c/${SESSION}?space=report`,
    });
    await waitFor(() => expect(held).toHaveLength(1));
    // The viewer opens a file in the foreground, a new tab, before Report's tab exists.
    const { store } = workspaceTabsSession(SESSION);
    await act(() => store.open({ place: { kind: "files", path: "notes.md" } }, { opener: "user" }));
    const files = store.tabs().find((each) => "place" in each && each.place.kind === "files")!;
    expect(store.selectedTabId()).toBe(files.id);
    await act(async () => held[0]!.answer());
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(2));
    expect(store.selectedTabId()).toBe(files.id);
  });

  it("ends the opening screen for a link whose space tab can't open", async () => {
    const { store } = workspaceTabsSession(SESSION);
    for (let index = 0; index < MAX_WORKSPACE_TABS; index += 1) {
      // oxlint-disable-next-line no-await-in-loop -- each tab opens after the one before
      await store.open(fillerTab(index), {
        opener: "user",
        disposition: "background",
        position: "end",
      });
    }
    beginSpaceOpening("board", "Board");
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderWithSpaces(<WorkspaceTabsPanel {...panelProps()} />, {
      queryClient,
      path: `/c/${SESSION}?space=board`,
    });
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Couldn't open a tab for Board. Close some workspace tabs to open more.",
      ),
    );
    await waitFor(() => expect(useSpaceRailRequest.getState().opening).toBeNull());
    expect(useSpaceRailRequest.getState().requested).toBeNull();
  });

  it("lets later picks show their space after a request whose tab can't open", async () => {
    const { store } = workspaceTabsSession(SESSION);
    for (let index = 0; index < MAX_WORKSPACE_TABS - 1; index += 1) {
      // oxlint-disable-next-line no-await-in-loop -- each tab opens after the one before
      await store.open(fillerTab(index), {
        opener: "user",
        disposition: "background",
        position: "end",
      });
    }
    // Tabs in panes still count toward the cap. Keep just one filler in the strip for selection.
    for (const tab of store.tabs().slice(1)) {
      setAppPaneHost(SESSION, tab.id, document.createElement("div"));
    }
    const { queryClient, rerender } = renderPanel();
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(1));
    // Report is shown too, but the session is at the tab cap.
    shown = [BOARD, REPORT];
    await act(() => queryClient.invalidateQueries());
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Couldn't open a tab for Report. Close some workspace tabs to open more.",
      ),
    );
    // A request made after the refusal ends at once instead of waiting for a tab.
    act(() => requestSpaceRailTab(SESSION, "space:report", { maximize: true }));
    await waitFor(() => expect(useSpaceRailRequest.getState().requested).toBeNull());
    const boardTab = store
      .tabs()
      .find((each) => "place" in each && spaceKeyOfTab(each) === "space:board")!;
    act(() => store.select(boardTab.id));
    rerender({ maximized: true, sidebarOpen: false, onOpenSidebar: vi.fn() });
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(`/c/${SESSION}?space=board`),
    );
    expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe("board");
  });

  it("gives the screen back when the only full-screen space's tab closes", async () => {
    renderFullScreen();
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(1));
    await waitFor(() => expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe("board"));
    closeSelectedTab();
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
    await waitFor(() => expect(fullScreenShown()).toHaveTextContent("false"));
  });

  it("gives the screen back when the session stops showing its only full-screen space", async () => {
    const { queryClient } = renderFullScreen();
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(1));
    await waitFor(() => expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe("board"));
    shown = [];
    await act(() => queryClient.invalidateQueries());
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
    await waitFor(() => expect(fullScreenShown()).toHaveTextContent("false"));
  });

  it("doesn't show a space again that the session stops showing as it fills the screen", async () => {
    const { linkBodies, unexpected } = await serveSessionSpacesOverFetch();
    const { queryClient } = renderFullScreen();
    // Board fills the screen and the panel asks for the URL naming it; the list drops Board before
    // that URL lands.
    let locationWhenDropped: string | null = null;
    const unsubscribe = useSpaceRailRequest.subscribe((state) => {
      if (state.fullScreenSpaceId !== "board") return;
      unsubscribe();
      locationWhenDropped = screen.getByLabelText("location").textContent;
      shown = [];
      queryClient.setQueryData(sessionSpacesKey(SESSION), []);
    });
    try {
      await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
      await waitFor(() => expect(fullScreenShown()).toHaveTextContent("false"));
      await settle();
    } finally {
      unsubscribe();
    }
    expect(locationWhenDropped).toBe(`/c/${SESSION}`);
    expect(linkBodies).toEqual([]);
    expect(unexpected).toEqual([]);
    expect(spaceTabsInStore()).toHaveLength(0);
    // The URL no longer names the gone space, so a reload or Back doesn't show it again.
    expect(screen.getByLabelText("location").textContent).toBe(`/c/${SESSION}`);
  });

  it("shows a hidden space again when a later link names it full screen", async () => {
    let navigate: ReturnType<typeof useNavigate> | null = null;
    function NavigateProbe() {
      navigate = useNavigate();
      return null;
    }
    const { linkBodies, unexpected } = await serveSessionSpacesOverFetch();
    const { queryClient } = renderWithSpaces(
      <>
        <FullScreenPanel {...panelProps()} />
        <NavigateProbe />
      </>,
      { path: `/c/${SESSION}` },
    );
    await waitFor(() =>
      expect(screen.getByLabelText("location").textContent).toBe(`/c/${SESSION}?space=board`),
    );
    // Board is hidden elsewhere; its tab and its URL go.
    shown = [];
    await act(() => queryClient.invalidateQueries());
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
    await waitFor(() =>
      expect(screen.getByLabelText("location").textContent).toBe(`/c/${SESSION}`),
    );
    expect(linkBodies).toEqual([]);
    // A link to the URL the panel wrote before is still a link, and shows the space again.
    act(() => navigate!(`/c/${SESSION}?space=board`));
    await waitFor(() => expect(linkBodies).toEqual([{ linked: true, handles_actions: false }]));
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(1));
    await waitFor(() => expect(fullScreenShown()).toHaveTextContent("true"));
    expect(screen.getByLabelText("location").textContent).toBe(`/c/${SESSION}?space=board`);
    expect(unexpected).toEqual([]);
  });

  it("keeps full screen when another space's tab takes a closed one's place", async () => {
    shown = [BOARD, REPORT];
    renderFullScreen();
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(2));
    const { store } = workspaceTabsSession(SESSION);
    const report = store
      .tabs()
      .find((each) => "place" in each && spaceKeyOfTab(each) === "space:report")!;
    act(() => store.select(report.id));
    await waitFor(() => expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe("report"));
    closeSelectedTab();
    await waitFor(() => expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe("board"));
    expect(fullScreenShown()).toHaveTextContent("true");
  });

  it("hides a space from the session when its tab closes", async () => {
    renderPanel();
    const tab = await within(workspaceTabs()).findByRole("tab", { name: /Board/ });
    fireEvent.click(tab);
    fireEvent.click(screen.getByRole("button", { name: "Close Board" }));
    await waitFor(() =>
      expect(linkSpaceToSession).toHaveBeenCalledWith("board", SESSION, false, expect.anything()),
    );
    expect(spaceTabsInStore()).toHaveLength(0);
  });

  it("says so when a full strip has no room for a shown space's tab", async () => {
    const { store } = workspaceTabsSession(SESSION);
    for (let index = 0; index < MAX_WORKSPACE_TABS; index += 1) {
      // oxlint-disable-next-line no-await-in-loop -- each tab opens after the one before
      const result = await store.open(fillerTab(index), {
        opener: "user",
        disposition: "background",
        position: "end",
      });
      if (!result.ok) break;
    }
    expect(store.tabs()).toHaveLength(MAX_WORKSPACE_TABS);
    renderPanel();
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Couldn't open a tab for Board. Close some workspace tabs to open more.",
      ),
    );
    expect(spaceTabsInStore()).toHaveLength(0);
  });

  it("removes the tab of a space hidden from the session elsewhere", async () => {
    const { queryClient } = renderPanel();
    await within(workspaceTabs()).findByRole("tab", { name: /Board/ });
    shown = [];
    await act(() => queryClient.invalidateQueries());
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
    expect(linkSpaceToSession).not.toHaveBeenCalled();
  });

  it("keeps the strip and the space shown full screen in step when the selected space goes", async () => {
    shown = [BOARD, REPORT, TRACKER];
    const { queryClient, rerender } = renderPanel();
    const tab = (name: RegExp) => within(workspaceTabs()).findByRole("tab", { name });
    await tab(/Incident tracker/);
    const { store } = workspaceTabsSession(SESSION);
    const idOf = (id: string) =>
      store.tabs().find((each) => "place" in each && spaceKeyOfTab(each) === `space:${id}`)!.id;
    act(() => store.select(idOf("board")));
    act(() => store.select(idOf("report")));
    expect(await tab(/Report/)).toHaveAttribute("aria-selected", "true");
    // Hidden elsewhere: the strip goes back to Board, though Tracker follows Report in the list.
    shown = [BOARD, TRACKER];
    await act(() => queryClient.invalidateQueries());
    await waitFor(() =>
      expect(within(workspaceTabs()).queryByRole("tab", { name: /Report/ })).toBeNull(),
    );
    expect(await tab(/Board/)).toHaveAttribute("aria-selected", "true");

    rerender({ maximized: true, sidebarOpen: false, onOpenSidebar: vi.fn() });
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(`/c/${SESSION}?space=board`),
    );
    expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe("board");
  });

  it("drops a saved tab whose space the session no longer shows, and keeps one it does", async () => {
    const { store } = workspaceTabsSession(SESSION);
    await store.open({ place: { kind: "space", id: "report" } }, { opener: "user" });
    await store.open({ place: { kind: "space", id: "board" } }, { opener: "user" });
    renderPanel();
    await within(workspaceTabs()).findByRole("tab", { name: /Board/ });
    await waitFor(() =>
      expect(spaceTabsInStore().map((tab) => "place" in tab && tab.place)).toEqual([
        { kind: "space", id: "board" },
      ]),
    );
    expect(linkSpaceToSession).not.toHaveBeenCalled();
  });

  it("shows a space picked after a saved selected tab's space is gone", async () => {
    shown = [BOARD, TRACKER];
    const { store } = workspaceTabsSession(SESSION);
    for (const id of ["board", "tracker", "report"])
      // oxlint-disable-next-line no-await-in-loop -- saved in strip order
      await store.open({ place: { kind: "space", id } }, { opener: "user" });
    const { rerender } = renderPanel();
    await waitFor(() =>
      expect(spaceTabsInStore().map((tab) => "place" in tab && tab.place)).toEqual([
        { kind: "space", id: "board" },
        { kind: "space", id: "tracker" },
      ]),
    );
    // The strip moved to a surviving tab; the viewer picks the other one.
    const landed = store.selectedTab();
    const picked = landed && spaceKeyOfTab(landed) === "space:board" ? "tracker" : "board";
    const pick = store
      .tabs()
      .find((each) => "place" in each && spaceKeyOfTab(each) === `space:${picked}`)!;
    act(() => store.select(pick.id));
    rerender({ maximized: true, sidebarOpen: false, onOpenSidebar: vi.fn() });
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(`/c/${SESSION}?space=${picked}`),
    );
    expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe(picked);
  });

  it("offers New space and the session's spaces on the New tab page", async () => {
    shown = [];
    renderPanel();
    expect(await screen.findByRole("option", { name: /^Space/ })).toBeInTheDocument();
    // Hidden spaces show again from their row.
    fireEvent.click(await screen.findByRole("option", { name: /^Report/ }));
    await waitFor(() =>
      expect(linkSpaceToSession).toHaveBeenCalledWith("report", SESSION, true, {
        handlesActions: false,
      }),
    );
    expect(within(workspaceTabs()).getByRole("tab", { name: /Report/ })).toBeInTheDocument();
  });

  /** Opens New space from the New tab page after Board showed; resolves to its draft tab. */
  async function openNewSpaceDraft(queryClient: QueryClient) {
    fireEvent.click(await within(workspaceTabs()).findByRole("tab", { name: /Board/ }));
    expect(await screen.findByText("shows Board")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "New tab" }));
    fireEvent.click(await screen.findByRole("option", { name: /^Space/ }));
    const draft = await within(workspaceTabs()).findByRole("tab", { name: /New space/ });
    await waitFor(() => expect(draft).toHaveAttribute("aria-selected", "true"));
    // Still selected once the draft is listed and the spaces queries have settled.
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(2));
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(draft).toHaveAttribute("aria-selected", "true");
    return draft;
  }
  const draftTabsInStore = () =>
    spaceTabsInStore().filter(
      (tab) => "place" in tab && tab.place.kind === "space" && !tab.place.id,
    );

  it("opens New space as its own tab from the New tab page, and Cancel closes it", async () => {
    const { queryClient } = renderPanel();
    await openNewSpaceDraft(queryClient);
    expect(linkSpaceToSession).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(within(workspaceTabs()).queryByRole("tab", { name: /New space/ })).toBeNull(),
    );
    expect(draftTabsInStore()).toHaveLength(0);
    expect(screen.queryByRole("textbox", { name: "Describe the space" })).toBeNull();
  });

  it("replaces the New space tab with the built space's own", async () => {
    vi.mocked(createSpace).mockResolvedValue(TRACKER);
    vi.mocked(openSpaceSession).mockResolvedValue("sent");
    const { queryClient } = renderPanel();
    await openNewSpaceDraft(queryClient);
    fireEvent.change(screen.getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "An incident tracker for my team" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Build" }));

    await waitFor(() =>
      expect(
        within(workspaceTabs()).getByRole("tab", { name: /Incident tracker/ }),
      ).toHaveAttribute("aria-selected", "true"),
    );
    await waitFor(() =>
      expect(within(workspaceTabs()).queryByRole("tab", { name: /New space/ })).toBeNull(),
    );
    expect(draftTabsInStore()).toHaveLength(0);
  });

  it("keeps a tab reopened while its space's hide is pending", async () => {
    renderPanel();
    fireEvent.click(await within(workspaceTabs()).findByRole("tab", { name: /Board/ }));
    const held = holdLinks();
    fireEvent.click(screen.getByRole("button", { name: "Close Board" }));
    await waitFor(() => expect(held).toHaveLength(1));
    act(() => {
      workspaceTabsSession(SESSION).store.reopenClosed();
    });
    expect(spaceTabsInStore()).toHaveLength(1);
    // The hide lands, then the show the reopen asked for.
    await act(async () => held[0].answer());
    await waitFor(() => expect(held).toHaveLength(2));
    expect(held[1].show).toBe(true);
    expect(spaceTabsInStore()).toHaveLength(1);
    await act(async () => held[1].answer());
    await waitFor(() => expect(shown.map((space) => space.id)).toEqual(["board"]));
    expect(spaceTabsInStore()).toHaveLength(1);
  });

  it("doesn't bring back a tab closed while its space's show is pending", async () => {
    shown = [];
    renderPanel();
    const held = holdLinks();
    fireEvent.click(await screen.findByRole("option", { name: /^Report/ }));
    await waitFor(() => expect(held).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Close Report" }));
    await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
    // The show lands, then the hide the close asked for.
    await act(async () => held[0].answer());
    await waitFor(() => expect(held).toHaveLength(2));
    expect(held[1].show).toBe(false);
    expect(spaceTabsInStore()).toHaveLength(0);
    await act(async () => held[1].answer());
    await waitFor(() => expect(shown).toEqual([]));
    expect(spaceTabsInStore()).toHaveLength(0);
  });

  it("keeps a saved pinned, selected space tab through a failed first fetch", async () => {
    const { store } = workspaceTabsSession(SESSION);
    await store.open({ place: { kind: "files" } }, { opener: "user", disposition: "new" });
    const opened = await store.open({ place: { kind: "space", id: "board" } }, { opener: "user" });
    if (!opened.ok) throw new Error("no space tab");
    store.setPinned([opened.tabId], true);
    const before = store.tabs().map((tab) => tab.id);
    vi.mocked(getSessionSpaces).mockRejectedValueOnce(new Error("Request failed (503)"));
    const { queryClient } = renderPanel();
    await waitFor(() => expect(getSessionSpaces).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(store.tabs().map((tab) => tab.id)).toEqual(before);

    await act(() => queryClient.invalidateQueries());
    expect(await screen.findByText("shows Board")).toBeInTheDocument();
    expect(store.tabs().map((tab) => tab.id)).toEqual(before);
    expect(store.findTab(opened.tabId)).toMatchObject({ pinned: true });
    expect(store.selectedTabId()).toBe(opened.tabId);
  });

  it("offers no spaces on a New tab page shown as a pane, as a space shows only in the sidebar", async () => {
    panesGate.shown = true;
    renderPanel({ appPaneAgentKey: "terminal:agent" });
    await within(workspaceTabs()).findByRole("tab", { name: /Board/ });
    const { store } = workspaceTabsSession(SESSION);
    const page = await store.open(
      { place: { kind: "new" } },
      { opener: "user", disposition: "new" },
    );
    if (!page.ok) throw new Error("no New tab");
    const host = document.body.appendChild(document.createElement("div"));
    act(() => {
      openTabAsPane(SESSION, page.tabId, { agentKey: "terminal:agent" });
      setAppPaneHost(SESSION, page.tabId, host);
    });
    await waitFor(() => expect(within(host).getAllByRole("option").length).toBeGreaterThan(0));
    expect(within(host).queryByRole("option", { name: /^Space/ })).toBeNull();
    expect(within(host).queryByRole("option", { name: /^Board/ })).toBeNull();
    expect(within(host).queryByRole("option", { name: /^Report/ })).toBeNull();
    host.remove();
  });

  describe("when the server refuses", () => {
    const refuse = () =>
      vi.mocked(linkSpaceToSession).mockRejectedValue(new Error("Request failed (500)"));

    it("brings a closed tab back when its space can't be hidden, with nothing left to reopen", async () => {
      renderPanel();
      fireEvent.click(await within(workspaceTabs()).findByRole("tab", { name: /Board/ }));
      refuse();
      fireEvent.click(screen.getByRole("button", { name: "Close Board" }));
      await waitFor(() =>
        expect(toast.error).toHaveBeenCalledWith("Couldn't hide Board from this session"),
      );
      expect(
        await within(workspaceTabs()).findByRole("tab", { name: /Board/ }),
      ).toBeInTheDocument();
      expect(spaceTabsInStore()).toHaveLength(1);
      // The close was undone, so Reopen closed tab has no second Board tab to offer.
      act(() => {
        expect(workspaceTabsSession(SESSION).store.reopenClosed()).toBeNull();
      });
      expect(spaceTabsInStore()).toHaveLength(1);
    });

    it("says nothing of a refused hide the viewer already took back by reopening", async () => {
      renderPanel();
      fireEvent.click(await within(workspaceTabs()).findByRole("tab", { name: /Board/ }));
      const held = holdLinks();
      fireEvent.click(screen.getByRole("button", { name: "Close Board" }));
      await waitFor(() => expect(held).toHaveLength(1));
      act(() => {
        workspaceTabsSession(SESSION).store.reopenClosed();
      });
      await act(async () => held[0].refuse());
      await waitFor(() => expect(held).toHaveLength(2));
      await act(async () => held[1].answer());
      await waitFor(() => expect(spaceTabsInStore()).toHaveLength(1));
      expect(toast.error).not.toHaveBeenCalled();
    });

    it("repairs the session whose hide was refused after the viewer moved to another", async () => {
      const { rerender } = renderPanel();
      fireEvent.click(await within(workspaceTabs()).findByRole("tab", { name: /Board/ }));
      let reject: (error: Error) => void = () => {};
      vi.mocked(linkSpaceToSession).mockImplementation(
        () =>
          new Promise((_resolve, fail) => {
            reject = fail;
          }),
      );
      fireEvent.click(screen.getByRole("button", { name: "Close Board" }));
      await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalled());
      expect(spaceTabsInStore()).toHaveLength(0);

      rerender({ conversationId: OTHER, rootSessionId: OTHER });
      await screen.findByRole("tablist", { name: "Workspace tabs" });
      await act(async () => reject(new Error("Request failed (500)")));
      await waitFor(() =>
        expect(toast.error).toHaveBeenCalledWith("Couldn't hide Board from this session"),
      );
      // The other session is left as it was.
      const otherSpaceTabs = () =>
        workspaceTabsSession(OTHER)
          .store.tabs()
          .filter((tab) => "place" in tab && tab.place.kind === "space");
      expect(otherSpaceTabs()).toHaveLength(0);

      rerender({ conversationId: SESSION, rootSessionId: SESSION });
      expect(
        await within(workspaceTabs()).findByRole("tab", { name: /Board/ }),
      ).toBeInTheDocument();
      expect(spaceTabsInStore()).toHaveLength(1);
      act(() => {
        expect(workspaceTabsSession(SESSION).store.reopenClosed()).toBeNull();
      });
      expect(spaceTabsInStore()).toHaveLength(1);
      expect(otherSpaceTabs()).toHaveLength(0);
    });

    it("takes back a reopened tab whose space can't be shown again", async () => {
      renderPanel();
      fireEvent.click(await within(workspaceTabs()).findByRole("tab", { name: /Board/ }));
      fireEvent.click(screen.getByRole("button", { name: "Close Board" }));
      await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
      refuse();
      act(() => {
        workspaceTabsSession(SESSION).store.reopenClosed();
      });
      await waitFor(() =>
        expect(toast.error).toHaveBeenCalledWith("Couldn't show Board in this session"),
      );
      await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
    });

    it("names the space whose show was refused after the viewer moved to another session", async () => {
      const { rerender } = renderPanel();
      fireEvent.click(await within(workspaceTabs()).findByRole("tab", { name: /Board/ }));
      fireEvent.click(screen.getByRole("button", { name: "Close Board" }));
      await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
      let reject: (error: Error) => void = () => {};
      vi.mocked(linkSpaceToSession).mockImplementation(
        () =>
          new Promise((_resolve, fail) => {
            reject = fail;
          }),
      );
      act(() => {
        workspaceTabsSession(SESSION).store.reopenClosed();
      });
      await waitFor(() =>
        expect(linkSpaceToSession).toHaveBeenLastCalledWith("board", SESSION, true, {
          handlesActions: false,
        }),
      );

      rerender({ conversationId: OTHER, rootSessionId: OTHER });
      await screen.findByRole("tablist", { name: "Workspace tabs" });
      await act(async () => reject(new Error("Request failed (500)")));
      await waitFor(() =>
        expect(toast.error).toHaveBeenCalledWith("Couldn't show Board in this session"),
      );

      // Back in the session, the tab of the space it still doesn't show is gone.
      rerender({ conversationId: SESSION, rootSessionId: SESSION });
      await screen.findByRole("tablist", { name: "Workspace tabs" });
      await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
    });

    it("takes back a hidden space's tab chosen on the New tab page when it can't be shown", async () => {
      shown = [];
      renderPanel();
      refuse();
      fireEvent.click(await screen.findByRole("option", { name: /^Report/ }));
      await waitFor(() =>
        expect(toast.error).toHaveBeenCalledWith("Couldn't show Report in this session"),
      );
      await waitFor(() => expect(spaceTabsInStore()).toHaveLength(0));
      expect(within(workspaceTabs()).queryByRole("tab", { name: /Report/ })).toBeNull();
    });
  });
});
