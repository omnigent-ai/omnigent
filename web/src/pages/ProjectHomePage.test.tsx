import { TooltipProvider } from "@/components/ui/tooltip";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import {
  Link,
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  type InitialEntry,
} from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { ProjectHomePage } from "./ProjectHomePage";
import { resetSharedWidthStoreForTesting } from "@/hooks/useResizablePanel";
import { readPanelSizePreference, writePanelSizePreference } from "@/lib/panelSizePreferences";
import { useProjectComposerStore } from "@/projectHome/ProjectHomeHeader";
import {
  OPEN_TICKET_PAGE_STATE,
  RETURN_ON_TICKET_CLOSE_STATE,
} from "@/projectHome/projectHomeNavigation";
import type { ProjectSummary } from "@/hooks/useConversations";
import type * as ProjectSummaryModule from "@/projectHome/ProjectSummary";
import { usePhoneHeaderBackAction } from "@/shell/phoneHeaderBack";

const mocks = vi.hoisted(() => ({
  isMobile: false,
  ticketsEnabled: false,
  hasHome: false,
  projectId: null as string | null,
}));
const originalInnerWidth = window.innerWidth;

vi.mock(import("@/hooks/useIsMobileViewport"), async (importOriginal) => ({
  ...(await importOriginal()),
  useIsMobileViewport: () => mocks.isMobile,
}));
vi.mock("@/shell/Sidebar", () => ({ useProjectFolderMenu: vi.fn() }));
vi.mock("@/shell/NewChatDialog", () => ({
  NewChatLandingScreen: ({
    projectName,
    onSessionStarted,
  }: {
    projectName: string;
    onSessionStarted: () => void;
  }) => (
    <button type="button" onClick={() => onSessionStarted()}>
      Start session in {projectName}
    </button>
  ),
}));
vi.mock("@/projectHome/useProjectTickets", () => ({
  useProjectTicketsEnabled: () => mocks.ticketsEnabled,
  useTicketStagesEnabled: () => false,
  // No project row by default, so the board's seen marker and file viewer stay idle.
  useTicketProject: () => ({
    projectId: mocks.projectId,
    projects: { isLoading: false, isError: false },
  }),
}));
vi.mock("@/projectHome/ProjectOrchestrator", () => ({
  teamMemberCharter: () => undefined,
  ProjectPersonaChat: ({ onClose }: { onClose: () => void }) => (
    <button type="button" onClick={onClose}>
      Close team member chat
    </button>
  ),
  ProjectOrchestrator: ({ onClose }: { onClose?: () => void }) => (
    <>
      <output data-testid="project-orchestrator">Open saved session</output>
      {onClose && (
        <button type="button" onClick={onClose}>
          Close orchestrator
        </button>
      )}
    </>
  ),
}));
vi.mock("@/projectHome/ProjectTicketBoard", async () => {
  const routing = await import("@/lib/routing");
  const { ticketPanelSearch } = await import("@/projectHome/projectHomeNavigation");
  // Like a real card, this link keeps the board's tab and filters.
  function BoardCard() {
    const [search] = routing.useSearchParams();
    return (
      <routing.Link to={ticketPanelSearch("ticket-3", search)}>Board card ticket-3</routing.Link>
    );
  }
  return {
    ProjectTicketBoard: () => (
      <div data-testid="ticket-board">
        <Link to="?ticket=ticket-1">Open ticket ticket-1</Link>
        <BoardCard />
      </div>
    ),
  };
});
vi.mock(import("@/projectHome/projectHomeFile"), async (importOriginal) => ({
  ...(await importOriginal()),
  useProjectHomeSetting: () => ({
    homePageId: mocks.hasHome ? "home-file" : null,
    canChoose: false,
    setHomePage: vi.fn(),
    saving: false,
  }),
  useProjectHomeFile: () =>
    mocks.hasHome
      ? { status: "loading" as const, file: null }
      : { status: "none" as const, file: null },
  ProjectHomePageView: ({
    renderToolbar,
    beside,
    pageHidden,
  }: {
    renderToolbar: (controls: ReactNode) => ReactNode;
    beside?: ReactNode;
    pageHidden?: boolean;
  }) => (
    <>
      {renderToolbar(null)}
      <p hidden={pageHidden}>Home body</p>
      {beside}
    </>
  ),
}));
vi.mock("@/projectHome/ProjectTicketPanel", () => ({
  ProjectTicketPanel: ({
    ticketId,
    onClose,
    expanded,
    onExpandedChange,
  }: {
    ticketId: string;
    onClose: () => void;
    expanded?: boolean;
    onExpandedChange?: (expanded: boolean) => void;
  }) => (
    <>
      <input aria-label="Ticket draft" />
      <Link to="/c/worker">Chat with worker</Link>
      <Link to="?ticket=ticket-2">Related ticket</Link>
      {onExpandedChange && (
        <button type="button" onClick={() => onExpandedChange(!expanded)}>
          {expanded ? "Restore ticket panel" : "Expand ticket"}
        </button>
      )}
      <button type="button" onClick={onClose}>
        Close ticket {ticketId}
      </button>
    </>
  ),
  ProjectOrchestratorPanel: ({ onClose }: { onClose: () => void }) => (
    <button type="button" onClick={onClose}>
      Close orchestrator
    </button>
  ),
}));

// Tab bodies stand in for the real views; the tab bar itself stays real.
vi.mock("@/projectHome/ProjectSummary", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectSummaryModule>()),
  ProjectSummary: () => <p>Summary body</p>,
}));
vi.mock("@/projectHome/ProjectRules", () => ({ ProjectRules: () => <p>Rules body</p> }));
vi.mock("@/projectHome/ProjectFilesView", () => ({
  ProjectFilesView: () => <p>Files body</p>,
}));
vi.mock("@/projectHome/ProjectKanbanBoard", async () => {
  const { Link: ProjectLink } = await import("@/lib/routing");
  return {
    ProjectKanbanBoard: ({
      quickViewHref,
      selectedSessionId,
    }: {
      quickViewHref?: (conversationId: string) => string;
      selectedSessionId: string | null;
    }) => (
      <>
        <output data-testid="selected-card">{selectedSessionId ?? "none"}</output>
        <ProjectLink to="/c/session-1">Open session</ProjectLink>
        {quickViewHref && <ProjectLink to={quickViewHref("session-1")}>Quick view</ProjectLink>}
      </>
    ),
  };
});

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
}

/** Stands in for the top bar's Back button, which the page asks for on a phone. */
function PhoneBackProbe() {
  const back = usePhoneHeaderBackAction();
  return back ? (
    <button type="button" onClick={back.onBack}>
      {back.label}
    </button>
  ) : null;
}

function renderPage(entry: string | InitialEntry[], projects?: ProjectSummary[]) {
  // The page reads project data through React Query, as in the app.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (projects) client.setQueryData(["projects"], projects);
  const entries = typeof entry === "string" ? [entry] : entry;
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
        <TooltipProvider>
          <MemoryRouter initialEntries={entries} initialIndex={entries.length - 1}>
            <Routes>
              <Route path="/inbox" element={<output data-testid="inbox">Inbox</output>} />
              <Route path="/projects/:projectName" element={<ProjectHomePage />} />
              <Route
                path="/projects/:projectName/orchestrator"
                element={<ProjectHomePage orchestrator />}
              />
              <Route
                path="/c/:sessionId"
                element={<output data-testid="full-session">Session</output>}
              />
            </Routes>
            <LocationProbe />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: 1440 });
  mocks.isMobile = false;
  mocks.ticketsEnabled = false;
  mocks.hasHome = false;
  mocks.projectId = null;
  writePanelSizePreference("projectSessionPanelWidthPx", null);
  writePanelSizePreference("projectToolsPanelWidthPx", null);
  resetSharedWidthStoreForTesting();
  useProjectComposerStore.setState({ open: false });
});

/** The board shows the Board/Summary project views, with Board selected, and no Chat tab. */
function expectBoardTabs() {
  const views = screen.getByRole("tablist", { name: "Project views" });
  expect(within(views).getByRole("tab", { name: "Board" })).toHaveAttribute(
    "aria-selected",
    "true",
  );
  expect(within(views).getByRole("tab", { name: "Summary" })).toHaveAttribute(
    "aria-selected",
    "false",
  );
  expect(screen.queryByRole("tab", { name: "Chat" })).toBeNull();
}

describe("ProjectHomePage views", () => {
  it.each(["summary", "rules"])(
    "keeps the tab bar fixed and scrolls only the %s view below it",
    (tab) => {
      mocks.ticketsEnabled = true;
      renderPage(`/projects/Payments?tab=${tab}`);
      const scroller = screen.getByTestId("project-view-scroll");
      const body = screen.getByText(new RegExp(`^${tab} body$`, "i"));
      expect(scroller).toContainElement(body);
      expect(scroller).toHaveClass("overflow-y-auto");
      expect(scroller).not.toContainElement(screen.getByRole("tablist", { name: "Project views" }));
    },
  );

  it.each(["", "?ticket=ticket-1", "?tab=summary", "?tab=files", "?tab=rules"])(
    "clips the page frame so it can't scroll, for %s",
    (search) => {
      mocks.ticketsEnabled = true;
      renderPage(`/projects/Payments${search}`);
      // Hidden overflow still scrolls when a jump inside a panel reaches past the frame, which
      // shifted the whole page and left a blank gap at the bottom.
      const frame = screen.getByTestId("project-page-frame");
      expect(frame).toHaveClass("overflow-clip");
      expect(frame).not.toHaveClass("overflow-hidden");
      expect(frame).not.toHaveClass("overflow-y-auto");
    },
  );

  it.each(["files"])("opens legacy %s links beside the board", (tab) => {
    mocks.ticketsEnabled = true;
    renderPage(`/projects/Payments?tab=${tab}`);
    expect(screen.getByTestId("ticket-board")).toBeVisible();
    expect(screen.getByTestId("project-sidebar-scroll")).toContainElement(
      screen.getByText(new RegExp(`^${tab} body$`, "i")),
    );
  });

  it("opens the Lead from Agent team in place of the tools panel, keeping the tab", async () => {
    mocks.ticketsEnabled = true;
    mocks.projectId = "p".repeat(32);
    // The page's other reads stay pending; this checks only where the Lead link goes.
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
    onTestFinished(() => fetchSpy.mockRestore());
    renderPage("/projects/Payments?tab=summary&panel=team");
    const team = screen.getByRole("tabpanel", { name: "Agent team" });
    fireEvent.click(await within(team).findByRole("link", { name: "Lead" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      new RegExp(`^/projects/${"p".repeat(32)}/orchestrator\\?tab=summary$`),
    );
    expect(screen.queryByRole("tabpanel", { name: "Agent team" })).toBeNull();
  });

  it("gives a phone no tools rail, and opens a tool over the whole screen", () => {
    mocks.ticketsEnabled = true;
    mocks.isMobile = true;
    renderPage("/projects/Payments");
    expect(screen.queryByRole("complementary", { name: "Project sidebar" })).toBeNull();
    cleanup();
    renderPage("/projects/Payments?panel=files");
    const sidebar = screen.getByRole("complementary", { name: "Project sidebar" });
    expect(sidebar).toHaveClass("fixed", "inset-0");
    expect(screen.getByRole("tabpanel", { name: "Files" })).toContainElement(
      screen.getByText("Files body"),
    );
    expect(screen.queryByRole("tablist", { name: "Project tools" })).toBeNull();
    expect(screen.queryByRole("separator", { name: "Resize project sidebar" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Close project sidebar" }));
    expect(screen.queryByRole("complementary", { name: "Project sidebar" })).toBeNull();
  });

  it("resizes the tools panel by dragging and keyboard, retaining the width between tabs", () => {
    mocks.ticketsEnabled = true;
    renderPage("/projects/Payments?panel=files");
    const sidebar = screen.getByRole("complementary", { name: "Project sidebar" });
    const handle = screen.getByRole("separator", { name: "Resize project sidebar" });
    fireEvent.mouseDown(handle, { clientX: 1000 });
    fireEvent.mouseMove(window, { clientX: 900 });
    fireEvent.mouseUp(window);
    expect(sidebar).toHaveStyle({ width: "540px" });
    expect(readPanelSizePreference("projectToolsPanelWidthPx")).toBe(540);
    fireEvent.keyDown(handle, { key: "ArrowLeft" });
    expect(sidebar).toHaveStyle({ width: "560px" });
    fireEvent.click(screen.getByRole("tab", { name: "Agent team" }));
    expect(sidebar).toHaveStyle({ width: "560px" });
    fireEvent.click(screen.getByRole("button", { name: "Close project sidebar" }));
    expect(screen.queryByRole("separator", { name: "Resize project sidebar" })).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "Files" }));
    expect(sidebar).toHaveStyle({ width: "560px" });
  });

  it("opens, switches and collapses project tools while keeping Summary selected", () => {
    mocks.ticketsEnabled = true;
    renderPage("/projects/Payments?tab=summary");
    const tools = screen.getByRole("tablist", { name: "Project tools" });
    expect(screen.queryByRole("tabpanel")).toBeNull();
    fireEvent.click(within(tools).getByRole("tab", { name: "Files" }));
    expect(screen.getByRole("tabpanel", { name: "Files" })).toContainElement(
      screen.getByText("Files body"),
    );
    expect(screen.getByText("Summary body")).toBeVisible();
    expect(within(tools).queryByRole("tab", { name: "Rules" })).toBeNull();
    expect(within(tools).queryByRole("tab", { name: "Source connections" })).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "Rules" }));
    expect(screen.getByText("Rules body")).toBeVisible();
    expect(screen.getByRole("tabpanel", { name: "Files" })).toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: "Summary" }));
    fireEvent.click(screen.getByRole("button", { name: "Close project sidebar" }));
    expect(screen.queryByRole("tabpanel")).toBeNull();
    fireEvent.click(within(tools).getByRole("tab", { name: "Files" }));
    fireEvent.click(within(tools).getByRole("tab", { name: "Files" }));
    expect(screen.queryByRole("tabpanel")).toBeNull();
    fireEvent.keyDown(within(tools).getByRole("tab", { name: "Files" }), { key: "ArrowDown" });
    expect(within(tools).getByRole("tab", { name: "Automations" })).toHaveFocus();
    fireEvent.click(within(tools).getByRole("tab", { name: "Agent team" }));
    expect(screen.getByRole("tabpanel", { name: "Agent team" })).toBeVisible();
    expect(screen.getByText("Summary body")).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Close project sidebar" }));
    expect(screen.queryByRole("tabpanel")).toBeNull();
  });
});

describe("ProjectHomePage agent side chats", () => {
  const selectedTab = () =>
    within(screen.getByRole("tablist", { name: "Project views" }))
      .getAllByRole("tab")
      .find((tab) => tab.getAttribute("aria-selected") === "true")?.textContent;

  it.each([
    ["/orchestrator?tab=summary", "Lead side chat", "Close orchestrator", "Summary"],
    ["/orchestrator?tab=rules", "Lead side chat", "Close orchestrator", "Rules"],
    ["?tab=summary&persona=s1", "Team member side chat", "Close team member chat", "Summary"],
    ["?tab=rules&persona=s1", "Team member side chat", "Close team member chat", "Rules"],
  ])("opens %s beside the tab it was opened from", (target, panel, close, tab) => {
    mocks.ticketsEnabled = true;
    renderPage(`/projects/Payments${target}`);
    expect(screen.getByRole("complementary", { name: panel })).toBeVisible();
    expect(screen.getByText(`${tab} body`)).toBeVisible();
    expect(screen.queryByTestId("ticket-board")).toBeNull();
    expect(selectedTab()).toBe(tab);
    fireEvent.click(screen.getByRole("button", { name: close }));
    expect(screen.queryByRole("complementary", { name: panel })).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent(
      new RegExp(`^/projects/Payments\\?tab=${tab.toLowerCase()}$`),
    );
    expect(screen.getByText(`${tab} body`)).toBeVisible();
  });

  it.each(["/orchestrator", "?persona=s1"])(
    "keeps the Home page open with %s beside it",
    (target) => {
      mocks.ticketsEnabled = true;
      mocks.hasHome = true;
      mocks.projectId = "p".repeat(32);
      // The page's other reads stay pending; this checks only the layout.
      const fetchSpy = vi
        .spyOn(globalThis, "fetch")
        .mockImplementation(() => new Promise(() => {}));
      onTestFinished(() => fetchSpy.mockRestore());
      renderPage(`/projects/Payments${target}`);
      expect(screen.getByRole("complementary", { name: /side chat$/ })).toBeVisible();
      expect(screen.getByText("Home body")).toBeVisible();
      expect(screen.queryByTestId("ticket-board")).toBeNull();
      expect(selectedTab()).toBe("Home");
    },
  );

  it("gives the side chat the whole screen on a phone, keeping the tab", () => {
    mocks.ticketsEnabled = true;
    mocks.isMobile = true;
    renderPage("/projects/Payments/orchestrator?tab=summary");
    expect(screen.getByRole("complementary", { name: "Lead side chat" })).toHaveStyle({
      width: "100%",
    });
    expect(screen.getByText("Summary body")).not.toBeVisible();
    expect(selectedTab()).toBe("Summary");
  });
});

describe("ProjectHomePage tickets", () => {
  it.each(["", "?view=board"])("opens the board by default for %s", (search) => {
    mocks.ticketsEnabled = true;
    renderPage(`/projects/Payments${search}`);
    expect(screen.getByTestId("ticket-board")).toBeVisible();
    expectBoardTabs();
    expect(screen.queryByTestId("project-orchestrator")).toBeNull();
    expect(
      screen.queryByRole("complementary", {
        name: /^(Ticket details|Orchestrator|Lead side chat)$/,
      }),
    ).toBeNull();
  });

  it.each(["?orchestrator=1", "?view=chat", "?agent=primary"])(
    "resolves the saved orchestrator rather than embedding chat for %s",
    (target) => {
      mocks.ticketsEnabled = true;
      renderPage(`/projects/Payments${target}`);
      expect(screen.getByTestId("project-orchestrator")).toBeVisible();
      expect(screen.queryByTestId("ticket-board")).toBeNull();
      expect(screen.queryByRole("tablist", { name: "Project views" })).toBeNull();
    },
  );

  it.each(["button", "Escape"])(
    "opens a resizable Orchestrator beside the board and closes it with %s",
    (close) => {
      mocks.ticketsEnabled = true;
      renderPage("/projects/Payments/orchestrator?tickets=one");
      const panel = screen.getByRole("complementary", { name: "Lead side chat" });
      expect(screen.getByTestId("ticket-board")).toBeVisible();
      expect(screen.getByTestId("project-orchestrator")).toBeVisible();
      expectBoardTabs();
      const width = panel.style.width;
      fireEvent.keyDown(screen.getByRole("separator"), { key: "ArrowLeft" });
      expect(panel.style.width).not.toBe(width);
      if (close === "button")
        fireEvent.click(screen.getByRole("button", { name: "Close orchestrator" }));
      else fireEvent.keyDown(window, { key: "Escape" });
      expect(screen.getByTestId("location")).toHaveTextContent(
        /^\/projects\/Payments\?tickets=one$/,
      );
      expect(
        screen.queryByRole("complementary", {
          name: /^(Ticket details|Orchestrator|Lead side chat)$/,
        }),
      ).toBeNull();
      expect(screen.getByTestId("ticket-board")).toBeVisible();
    },
  );

  it("replaces the Orchestrator panel with ticket details when a board card is opened", () => {
    mocks.ticketsEnabled = true;
    renderPage("/projects/Payments/orchestrator");
    fireEvent.click(screen.getByRole("link", { name: "Open ticket ticket-1" }));
    expect(screen.getByRole("complementary", { name: "Ticket details" })).toBeVisible();
    expect(screen.queryByTestId("project-orchestrator")).toBeNull();
    expect(screen.getByTestId("ticket-board")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Close ticket ticket-1" }));
    expect(
      screen.queryByRole("complementary", {
        name: /^(Ticket details|Orchestrator|Lead side chat)$/,
      }),
    ).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
  });

  it.each(["view=chat", "agent=primary", "orchestrator=1"])(
    "preserves legacy ticket context without mounting a second session for %s",
    (target) => {
      mocks.ticketsEnabled = true;
      renderPage(`/projects/Payments?ticket=ticket-1&${target}`);
      expect(screen.queryByTestId("project-orchestrator")).toBeNull();
      expect(screen.getByTestId("ticket-board")).toBeVisible();
      expect(screen.getByRole("complementary", { name: "Ticket details" })).toBeVisible();
    },
  );
  it.each(["ticket-1", "new"])(
    "expands %s in place and restores the resized panel, board, and draft",
    (ticketId) => {
      mocks.ticketsEnabled = true;
      renderPage(`/projects/Payments?ticket=${ticketId}`);
      const panel = screen.getByRole("complementary", { name: "Ticket details" });
      const board = screen.getByTestId("ticket-board");
      const draft = screen.getByRole("textbox", { name: "Ticket draft" });
      fireEvent.change(draft, { target: { value: "Keep this draft" } });
      fireEvent.keyDown(screen.getByRole("separator"), { key: "ArrowLeft" });
      const width = panel.style.width;
      expect(width).toMatch(/px$/);

      fireEvent.click(screen.getByRole("button", { name: "Expand ticket" }));
      expect(panel).toHaveStyle({ width: "100%" });
      expect(board).not.toBeVisible();
      expect(screen.queryByRole("separator")).toBeNull();
      expect(draft).toHaveValue("Keep this draft");
      expect(screen.getByRole("textbox", { name: "Ticket draft" })).toBe(draft);

      fireEvent.click(screen.getByRole("button", { name: "Restore ticket panel" }));
      expect(panel).toHaveStyle({ width });
      expect(board).toBeVisible();
      expect(screen.getByTestId("ticket-board")).toBe(board);
      expect(screen.getByRole("separator")).toBeInTheDocument();
      expect(screen.getByRole("textbox", { name: "Ticket draft" })).toBe(draft);
      expect(draft).toHaveValue("Keep this draft");
    },
  );

  it("opens a ticket from its short link on its own page, and the next beside the board", () => {
    mocks.ticketsEnabled = true;
    renderPage([
      { pathname: "/projects/Payments", search: "?ticket=ticket-1", state: OPEN_TICKET_PAGE_STATE },
    ]);
    expect(screen.getByRole("complementary", { name: "Ticket details" })).toHaveStyle({
      width: "100%",
    });
    expect(screen.getByTestId("ticket-board")).not.toBeVisible();

    fireEvent.click(screen.getByRole("link", { name: "Related ticket" }));
    expect(screen.getByTestId("location")).toHaveTextContent("?ticket=ticket-2");
    expect(screen.getByTestId("ticket-board")).toBeVisible();
    expect(screen.getByRole("button", { name: "Expand ticket" })).toBeInTheDocument();
  });

  it("lets nested overlays take Escape before restoring, then closing the ticket", () => {
    mocks.ticketsEnabled = true;
    renderPage("/projects/Payments?ticket=ticket-1");
    fireEvent.click(screen.getByRole("button", { name: "Expand ticket" }));
    const panel = screen.getByRole("complementary", { name: "Ticket details" });
    const overlay = render(<div role="dialog" aria-modal="true" aria-label="Review ticket" />);
    fireEvent.keyDown(window, { key: "Escape" });
    expect(panel).toHaveStyle({ width: "100%" });
    overlay.unmount();

    act(() => useProjectComposerStore.getState().setOpen(true));
    fireEvent.keyDown(screen.getByTestId("project-floating-composer"), { key: "Escape" });
    expect(screen.queryByTestId("project-floating-composer")).toBeNull();
    expect(panel).toHaveStyle({ width: "100%" });

    fireEvent.keyDown(window, { key: "Escape" });
    expect(panel.style.width).not.toBe("100%");
    expect(screen.getByTestId("location")).toHaveTextContent("?ticket=ticket-1");
    fireEvent.keyDown(window, { key: "Escape" });
    expect(
      screen.queryByRole("complementary", {
        name: /^(Ticket details|Orchestrator|Lead side chat)$/,
      }),
    ).toBeNull();
  });

  describe("closing a ticket on a project with a Home page", () => {
    beforeEach(() => {
      mocks.ticketsEnabled = true;
      mocks.hasHome = true;
    });

    it("stays on the Board, keeping its grouping and filters", () => {
      renderPage("/projects/Payments?tab=board&group=kind&needs_you=1");
      const board = screen.getByTestId("ticket-board");
      fireEvent.click(screen.getByRole("link", { name: "Board card ticket-3" }));
      expect(screen.getByTestId("location")).toHaveTextContent(
        /^\/projects\/Payments\?tab=board&group=kind&needs_you=1&ticket=ticket-3$/,
      );
      fireEvent.click(screen.getByRole("button", { name: "Close ticket ticket-3" }));
      expect(screen.getByTestId("location")).toHaveTextContent(
        /^\/projects\/Payments\?tab=board&group=kind&needs_you=1$/,
      );
      // The same board stays mounted, so its scroll position and search carry over.
      expect(screen.getByTestId("ticket-board")).toBe(board);
      expect(screen.getByRole("button", { name: "Group: Kind" })).toBeInTheDocument();
      expectBoardTabs();
      expect(screen.queryByText("Home body")).toBeNull();
    });

    it("returns to the tab the ticket was opened from", () => {
      renderPage("/projects/Payments?tab=summary&ticket=ticket-1");
      expect(screen.getByRole("complementary", { name: "Ticket details" })).toBeVisible();
      expectBoardTabs();
      fireEvent.click(screen.getByRole("button", { name: "Close ticket ticket-1" }));
      expect(screen.getByTestId("location")).toHaveTextContent(
        /^\/projects\/Payments\?tab=summary$/,
      );
      expect(screen.getByText("Summary body")).toBeInTheDocument();
    });

    it("falls back to the Board for a link that names no tab", () => {
      renderPage("/projects/Payments?ticket=ticket-1&ask=3");
      fireEvent.keyDown(window, { key: "Escape" });
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments\?tab=board$/);
      expect(screen.getByTestId("ticket-board")).toBeVisible();
      expect(screen.queryByText("Home body")).toBeNull();
    });

    it("goes back to the Inbox when the Inbox opened it", () => {
      renderPage([
        "/inbox",
        {
          pathname: "/projects/Payments",
          search: "?ticket=ticket-1",
          state: RETURN_ON_TICKET_CLOSE_STATE,
        },
      ]);
      fireEvent.click(screen.getByRole("button", { name: "Close ticket ticket-1" }));
      expect(screen.getByTestId("inbox")).toBeInTheDocument();
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/inbox$/);
    });
  });

  it("resets expansion when closing or switching tickets", () => {
    mocks.ticketsEnabled = true;
    renderPage("/projects/Payments?ticket=ticket-1");
    fireEvent.click(screen.getByRole("button", { name: "Expand ticket" }));
    fireEvent.click(screen.getByRole("button", { name: "Close ticket ticket-1" }));
    fireEvent.click(screen.getByRole("link", { name: "Open ticket ticket-1" }));
    expect(screen.getByRole("button", { name: "Expand ticket" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Expand ticket" }));
    fireEvent.click(screen.getByRole("link", { name: "Related ticket" }));
    expect(screen.getByTestId("location")).toHaveTextContent("?ticket=ticket-2");
    expect(screen.getByRole("button", { name: "Expand ticket" })).toBeInTheDocument();
    expect(screen.getByTestId("ticket-board")).toBeVisible();
  });

  it.each([
    ["?ticket=ticket-1", "Ticket details"],
    ["/orchestrator", "Lead side chat"],
  ])("keeps the mobile %s panel full width", (target, panel) => {
    mocks.ticketsEnabled = true;
    mocks.isMobile = true;
    renderPage(`/projects/Payments${target}`);
    expect(screen.getByRole("complementary", { name: panel })).toHaveStyle({
      width: "100%",
    });
    expect(screen.getByTestId("ticket-board")).not.toBeVisible();
    expect(screen.queryByRole("button", { name: "Expand ticket" })).toBeNull();
    expect(screen.queryByRole("separator")).toBeNull();
  });

  it("opens a ticket as its own page on a phone, with Back to the board in the top bar", () => {
    mocks.ticketsEnabled = true;
    mocks.isMobile = true;
    renderPage("/projects/Payments?tab=summary&ticket=ticket-1");
    render(<PhoneBackProbe />);
    // The board's tabs, search and filters give the ticket the screen.
    expect(screen.queryByRole("tab", { name: "Board" })).toBeNull();
    expect(screen.getByRole("complementary", { name: "Ticket details" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Back to board" }));
    expect(screen.queryByRole("complementary", { name: "Ticket details" })).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/Payments?tab=summary");
    expect(screen.queryByRole("button", { name: "Back to board" })).toBeNull();
  });

  it("keeps a desktop ticket beside the board, with no top-bar Back", () => {
    mocks.ticketsEnabled = true;
    renderPage("/projects/Payments?ticket=ticket-1");
    render(<PhoneBackProbe />);
    expect(screen.getByTestId("ticket-board")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Back to board" })).toBeNull();
  });

  it.each([
    ["?ticket=ticket-1", "Ticket details", "Close ticket ticket-1"],
    ["/orchestrator", "Lead side chat", "Close orchestrator"],
  ])(
    "opens %s beside the board and preserves the normal New session composer",
    (search, panel, close) => {
      mocks.ticketsEnabled = true;
      renderPage(`/projects/Payments${search}`);
      expect(screen.getByTestId("ticket-board")).toBeInTheDocument();
      expect(screen.getByRole("complementary", { name: panel })).toBeInTheDocument();
      act(() => useProjectComposerStore.getState().setOpen(true));
      fireEvent.click(screen.getByRole("button", { name: "Start session in Payments" }));
      expect(screen.queryByTestId("project-floating-composer")).toBeNull();
      expect(screen.getByTestId("location")).toHaveTextContent(`/projects/Payments${search}`);
      fireEvent.click(screen.getByRole("button", { name: close }));
      expect(
        screen.queryByRole("complementary", {
          name: /^(Ticket details|Orchestrator|Lead side chat)$/,
        }),
      ).toBeNull();
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
    },
  );
});

afterEach(() => {
  cleanup();
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    writable: true,
    value: originalInnerWidth,
  });
  writePanelSizePreference("projectSessionPanelWidthPx", null);
  resetSharedWidthStoreForTesting();
});

describe("ProjectHomePage session navigation", () => {
  it.each([false, true])("opens a card directly in the session page (mobile=%s)", (mobile) => {
    mocks.isMobile = mobile;
    renderPage("/projects/Payments");
    expect(screen.getByTestId("selected-card")).toHaveTextContent("none");
    expect(screen.queryByRole("link", { name: "Quick view" })).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "Open session" }));
    expect(screen.getByTestId("location")).toHaveTextContent("/c/session-1");
    expect(screen.getByTestId("full-session")).toBeVisible();
    expect(
      screen.queryByRole("complementary", {
        name: /^(Ticket details|Orchestrator|Lead side chat)$/,
      }),
    ).toBeNull();
  });

  it.each([
    { mobile: false, tickets: false, query: "session=session-1" },
    { mobile: true, tickets: false, query: "session=session-1" },
    { mobile: false, tickets: true, query: "session=session-1" },
    { mobile: false, tickets: true, query: "ticket=ticket-1&session=session-1" },
    { mobile: true, tickets: true, query: "ticket=ticket-1&session=session-1" },
  ])(
    "redirects old session links to the full page (mobile=$mobile, tickets=$tickets, query=$query)",
    ({ mobile, tickets, query }) => {
      mocks.isMobile = mobile;
      mocks.ticketsEnabled = tickets;
      renderPage(`/projects/Payments?${query}`);
      expect(screen.getByTestId("location")).toHaveTextContent("/c/session-1");
      expect(screen.getByTestId("full-session")).toBeVisible();
      expect(
        screen.queryByRole("complementary", {
          name: /^(Ticket details|Orchestrator|Lead side chat)$/,
        }),
      ).toBeNull();
      expect(screen.queryByRole("link", { name: "Back to ticket" })).toBeNull();
    },
  );
});

describe("ProjectHomePage links by project ID", () => {
  const solo = { id: "c".repeat(32), name: "Solo" };
  const mine = { id: "a".repeat(32), name: "Same", owner_user_id: null };
  const theirs = { id: "b".repeat(32), name: "Same", owner_user_id: "ann@example.com" };
  const projects = [solo, mine, theirs];

  afterEach(() => cleanup());

  it("moves an older name link to the project's ID, keeping the open ticket", () => {
    mocks.ticketsEnabled = true;
    renderPage("/projects/Solo?ticket=ticket-1", projects);
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/projects/${solo.id}?ticket=ticket-1`,
    );
    expect(screen.getByRole("button", { name: "Close ticket ticket-1" })).toBeInTheDocument();
  });

  it("asks which project a name several projects share means", () => {
    mocks.ticketsEnabled = true;
    renderPage("/projects/Same?ticket=ticket-1", projects);
    const chooser = screen.getByTestId("project-name-chooser");
    const links = within(chooser).getAllByRole("link");
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      `/projects/${mine.id}?ticket=ticket-1`,
      `/projects/${theirs.id}?ticket=ticket-1`,
    ]);
    expect(links.map((link) => link.textContent)).toEqual([
      "SameYours",
      "SameOwned by ann@example.com",
    ]);
    expect(screen.queryByTestId("ticket-board")).toBeNull();
    fireEvent.click(links[1]);
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/projects/${theirs.id}?ticket=ticket-1`,
    );
    expect(screen.getByTestId("ticket-board")).toBeInTheDocument();
  });

  function serveProjectList(list: ProjectSummary[]) {
    return vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async () => new Response(JSON.stringify(list), { status: 200 }));
  }

  it("says a project isn't there, after rechecking the list, instead of an empty board", async () => {
    mocks.ticketsEnabled = true;
    const fetchList = serveProjectList(projects);
    renderPage(`/projects/${"d".repeat(32)}?ticket=ticket-1`, projects);
    // Nothing claims the project is missing until the recheck has settled.
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByLabelText("Loading project")).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("Project not found");
    expect(fetchList).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("ticket-board")).toBeNull();
    fetchList.mockRestore();
  });

  it("opens a project shared after the list was cached", async () => {
    mocks.ticketsEnabled = true;
    const justShared = { id: "e".repeat(32), name: "Just shared" };
    const fetchList = serveProjectList([...projects, justShared]);
    renderPage(`/projects/${justShared.id}`, projects);
    expect(await screen.findByTestId("ticket-board")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    fetchList.mockRestore();
  });
});

// reason= The merged project page renders the feature's board, which has no quick-view panel;
// the feature redirects session links to the session page. Owner decision needed.
describe.skip("ProjectHomePage session quick view", () => {
  it("opens a card's session beside the board and closes it from the panel or Escape", () => {
    renderPage("/projects/Payments");
    expect(screen.getByTestId("selected-card")).toHaveTextContent("none");

    fireEvent.click(screen.getByRole("link", { name: "Quick view" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/projects/Payments?session=session-1",
    );
    expect(screen.getByTestId("selected-card")).toHaveTextContent("session-1");

    fireEvent.click(screen.getByRole("button", { name: "Close session-1" }));
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
    expect(screen.queryByRole("button", { name: "Close session-1" })).toBeNull();

    fireEvent.click(screen.getByRole("link", { name: "Quick view" }));
    act(() => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    });
    expect(screen.queryByRole("button", { name: "Close session-1" })).toBeNull();
  });

  it("leaves phones on the full session page, with no quick view", () => {
    mocks.isMobile = true;
    renderPage("/projects/Payments?session=session-1");
    expect(screen.queryByRole("link", { name: "Quick view" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Close session-1" })).toBeNull();
    expect(screen.getByTestId("selected-card")).toHaveTextContent("none");
  });
});
