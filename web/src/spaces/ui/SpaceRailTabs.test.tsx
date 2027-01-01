import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { type ReactNode, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { sessionSpaceKey } from "@/lib/spaceFullScreenPreferences";
import { type OmnigentAnalyticsEvent, setOmnigentHostConfig } from "@/lib/host";
import {
  exitSpaceRailFullScreen,
  noteSpaceFrameConnected,
  noteSpaceStartFailed,
  rememberSpaceFullScreen,
  rememberSpaceFullScreenInSession,
  requestSpaceCreateSessionMenu,
  requestSpaceRailTab,
  beginSpaceOpening,
  resetSpaceRailRequests,
  setFullScreenSpace,
  spaceOpensFullScreen,
  useSpaceRailRequest,
  spaceCoversConversation,
} from "@/lib/spaceRailTabs";
import {
  type Space,
  createSpace,
  createSpaceFromTemplate,
  deleteSpace,
  getSessionSpaceChoices,
  getSessionSpaces,
  getSpace,
  getSpaceShelf,
  getSpaceSession,
  linkSpaceToSession,
  listSpaceTemplateShares,
} from "@/spaces/api/spaceApi";
import { openSpaceSession } from "@/spaces/host/spaceSession";
import {
  SpaceMobileDrawer,
  SpaceNewSessionPanel,
  SpaceRailTabStrip,
  resetSpaceTabOrders,
  useSpaceRailTabState,
} from "./SpaceRailTabs";
import { QueryClient } from "@tanstack/react-query";
import { ApiError } from "@/lib/sessionsApi";
import { sessionSpacesKey, spaceKey } from "./spaceQueries";
import { saveSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { SPACES_INFO, renderWithSpaces, spaceFixture } from "./testUtils";
import { useLocation, useNavigate } from "@/lib/routing";
import { resetSpaceDrafts } from "./spaceDrafts";
import { resetSpaceComposerDock, useSpaceComposerDock } from "@/lib/spaceComposerDock";
import { clearSessionDrafts, setSessionDraft } from "@/lib/sessionDrafts";
import { conversationRegistry } from "@/store/conversationRegistry";
import { resetSpaceStarts } from "./useAdoptStartedSpaceSession";
import type * as SpaceSessionModule from "@/spaces/host/spaceSession";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";
import type * as IdentityModule from "@/lib/identity";

// Fetch-level stand-in for the session's spaces list. A test sets `answer` to take those requests;
// every other request, and the list when `answer` is unset, goes through the real fetch.
const sessionSpacesFetch = vi.hoisted(() => ({
  answer: null as null | ((url: string) => Promise<Response>),
}));
vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    authenticatedFetch: (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (sessionSpacesFetch.answer !== null && url.includes("/sessions/")) {
        return sessionSpacesFetch.answer(url);
      }
      return actual.authenticatedFetch(input, init);
    },
  };
});

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSessionSpaces: vi.fn(),
  getSessionSpaceChoices: vi.fn(),
  linkSpaceToSession: vi.fn(),
  getSpace: vi.fn(),
  getSpaceShelf: vi.fn(),
  getSpaceSession: vi.fn(),
  createSpace: vi.fn(),
  createSpaceFromTemplate: vi.fn(),
  listSpaceTemplateShares: vi.fn(),
  deleteSpace: vi.fn(),
}));
vi.mock("@/spaces/host/spaceSession", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceSessionModule>()),
  openSpaceSession: vi.fn(),
}));
// The space itself (frame, comments) has its own tests; here it names itself and places its
// controls where the panel tells it.
vi.mock("./SpaceView", () => ({
  SpaceView: ({
    space,
    renderToolbar,
    toolbarTarget,
  }: {
    space: { name: string };
    renderToolbar: (commentsButton: ReactNode) => ReactNode;
    toolbarTarget: HTMLElement | null;
  }) => {
    const controls = <div data-testid="space-controls">{renderToolbar(null)}</div>;
    return (
      <>
        {toolbarTarget ? createPortal(controls, toolbarTarget) : controls}
        <p>shows {space.name}</p>
      </>
    );
  },
}));

const BOARD = spaceFixture({ id: "1", name: "Board" });
const REPORT = spaceFixture({ id: "2", name: "Report" });

const showTab = () => undefined;

/** The × on the named space's tab in the strip. */
function hideTab(label: string): HTMLElement {
  const row = screen
    .getAllByTestId("space-rail-tab")
    .find((element) => element.textContent?.includes(label));
  if (!row) throw new Error(`no tab named ${label}`);
  return within(row).getByRole("button", { name: "Hide from this session" });
}

function Rail({
  conversationId,
  readOnly = false,
  onShow = showTab,
  onReveal,
  mobile = false,
  panelOpen = true,
  initiallyShowing = false,
}: {
  conversationId: string;
  readOnly?: boolean;
  /** Returns false to leave the panel on another tab, as a session's restore can. */
  onShow?: () => boolean | void;
  onReveal?: () => void;
  mobile?: boolean;
  panelOpen?: boolean;
  /** Whether the session's restored tab is a space tab, as when the session is opened. */
  initiallyShowing?: boolean;
}) {
  const [showing, setShowing] = useState(initiallyShowing);
  const [maximized, setMaximized] = useState(false);
  const [toolbar, setToolbar] = useState<HTMLElement | null>(null);
  const state = useSpaceRailTabState(conversationId, {
    readOnly,
    showing,
    onShow: () => {
      if (onShow() !== false) setShowing(true);
    },
    onReveal,
    maximized,
    onMaximizedChange: (next) => setMaximized(next),
    mobile,
    panelOpen,
  });
  return (
    <div>
      <p aria-label="full screen">{maximized ? "yes" : "no"}</p>
      <button type="button" onClick={() => setMaximized((current) => !current)}>
        Toggle panel full screen
      </button>
      <div aria-label="bar" ref={setToolbar} />
      <SpaceRailTabStrip state={state} active />
      <ul aria-label="new items">
        {state.newItems.map((item) => (
          <li key={item.key}>
            <button type="button" onClick={item.onSelect}>
              {item.label}
            </button>
          </li>
        ))}
      </ul>
      {mobile ? (
        <SpaceMobileDrawer state={state} />
      ) : (
        <section aria-label="content">
          {state.selected
            ? state.render(state.selected, {
                shown: true,
                fullScreen: maximized,
                toolbar: maximized ? toolbar : null,
              })
            : "none"}
        </section>
      )}
    </div>
  );
}

beforeEach(() => {
  vi.mocked(getSessionSpaces).mockResolvedValue([BOARD, REPORT]);
  vi.mocked(getSessionSpaceChoices).mockResolvedValue([
    { ...BOARD, shown: true },
    { ...REPORT, shown: true },
  ]);
  vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD]);
  vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: [], hasOwned: true });
});

afterEach(() => {
  resetSpaceRailRequests();
  resetSpaceDrafts();
  resetSpaceStarts();
  resetSpaceTabOrders();
  localStorage.clear();
  vi.clearAllMocks();
});

describe("space tabs in a session's side panel", () => {
  it("lists the session's spaces, shows the selected one, and closing it shows the tab next to it", async () => {
    const onShow = vi.fn();
    renderWithSpaces(<Rail conversationId="conv_1" onShow={onShow} />);

    fireEvent.click(await screen.findByRole("tab", { name: "Report" }));
    expect(onShow).toHaveBeenCalled();
    expect(screen.getByRole("tab", { name: "Report" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Report");

    fireEvent.click(hideTab("Report"));
    await waitFor(() =>
      expect(linkSpaceToSession).toHaveBeenCalledWith("2", "conv_1", false, {
        handlesActions: true,
      }),
    );
    // The tab before it takes its place, not another kind of tab.
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Board");
    // The server's answer replaces the session's list.
    await waitFor(() => expect(screen.queryByRole("tab", { name: "Report" })).toBeNull());
  });

  it("names its × as hiding the space from this session", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" />);
    await screen.findByRole("tab", { name: "Report" });
    expect(hideTab("Report")).toHaveAccessibleName("Hide from this session");
    expect(hideTab("Board")).toHaveAccessibleName("Hide from this session");
    fireEvent.focus(hideTab("Report"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Hide from this session");
  });

  it("brings a hidden space back from the Open new menu and shows its tab", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    vi.mocked(getSessionSpaceChoices).mockResolvedValue([
      { ...BOARD, shown: true },
      { ...REPORT, shown: false },
    ]);
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT]);
    renderWithSpaces(<Rail conversationId="conv_1" />);
    await screen.findByRole("tab", { name: "Board" });

    const menu = screen.getByRole("list", { name: "new items" });
    fireEvent.click(within(menu).getByRole("button", { name: "Report" }));
    await waitFor(() =>
      expect(linkSpaceToSession).toHaveBeenCalledWith("2", "conv_1", true, {
        handlesActions: false,
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Report"),
    );
  });

  it("moves focus between the tabs with the arrow, Home and End keys, and pairs each tab with its panel", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" />);
    const board = await screen.findByRole("tab", { name: "Board" });
    const report = screen.getByRole("tab", { name: "Report" });
    // One tab stop: the first tab while none is selected.
    expect(board).toHaveAttribute("tabindex", "0");
    expect(report).toHaveAttribute("tabindex", "-1");

    board.focus();
    fireEvent.keyDown(board, { key: "ArrowRight" });
    expect(report).toHaveFocus();
    // Arrows wrap around the strip.
    fireEvent.keyDown(report, { key: "ArrowRight" });
    expect(board).toHaveFocus();
    fireEvent.keyDown(board, { key: "ArrowLeft" });
    expect(report).toHaveFocus();
    fireEvent.keyDown(report, { key: "Home" });
    expect(board).toHaveFocus();
    fireEvent.keyDown(board, { key: "End" });
    expect(report).toHaveFocus();
    // Moving focus does not select a tab; Enter or a click does.
    expect(report).toHaveAttribute("aria-selected", "false");

    fireEvent.click(report);
    const panel = await screen.findByRole("tabpanel", { name: "Report" });
    expect(report).toHaveAttribute("aria-controls", panel.id);
    // The selected tab is the tab stop, so Tab returns to it.
    expect(report).toHaveAttribute("tabindex", "0");
    expect(board).toHaveAttribute("tabindex", "-1");
  });

  it("shows a space the URL names again when it is hidden here, without taking its actions", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT]);
    renderWithSpaces(<Rail conversationId="conv_1" />, { path: "/c/conv_1?space=2" });

    await waitFor(() =>
      expect(linkSpaceToSession).toHaveBeenCalledWith("2", "conv_1", true, {
        handlesActions: false,
      }),
    );
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Report");
  });

  it("shows a hidden space from the Open new menu even when the choices list is still stale", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    // The choices list hasn't caught up with the hide, so it still says Report is shown.
    vi.mocked(getSessionSpaceChoices).mockResolvedValue([
      { ...BOARD, shown: true },
      { ...REPORT, shown: true },
    ]);
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT]);
    renderWithSpaces(<Rail conversationId="conv_1" />);
    await screen.findByRole("tab", { name: "Board" });

    fireEvent.click(
      within(screen.getByRole("list", { name: "new items" })).getByRole("button", {
        name: "Report",
      }),
    );
    await waitFor(() =>
      expect(linkSpaceToSession).toHaveBeenCalledWith("2", "conv_1", true, {
        handlesActions: false,
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Report"),
    );
  });

  it("keeps the tab the viewer chose while a hidden space's show is on its way", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    vi.mocked(getSessionSpaceChoices).mockResolvedValue([
      { ...BOARD, shown: true },
      { ...REPORT, shown: false },
    ]);
    let answer: (spaces: Space[]) => void = () => undefined;
    vi.mocked(linkSpaceToSession).mockReturnValue(
      new Promise<Space[]>((resolve) => {
        answer = resolve;
      }),
    );
    renderWithSpaces(<Rail conversationId="conv_1" />);
    await screen.findByRole("tab", { name: "Board" });

    fireEvent.click(
      within(screen.getByRole("list", { name: "new items" })).getByRole("button", {
        name: "Report",
      }),
    );
    await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalled());
    // The viewer picks another tab before the show answers.
    fireEvent.click(screen.getByRole("tab", { name: "Board" }));
    await act(async () => answer([BOARD, REPORT]));

    await waitFor(() => expect(screen.getByRole("tab", { name: "Report" })).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: "Board" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Board");
  });

  it("keeps the tab the viewer chose while a space the URL named is shown", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    let answer: (spaces: Space[]) => void = () => undefined;
    vi.mocked(linkSpaceToSession).mockReturnValue(
      new Promise<Space[]>((resolve) => {
        answer = resolve;
      }),
    );
    renderWithSpaces(<Rail conversationId="conv_1" />, { path: "/c/conv_1?space=2" });
    await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalled());

    // The viewer picks Board before the show answers.
    fireEvent.click(screen.getByRole("tab", { name: "Board" }));
    await act(async () => answer([BOARD, REPORT]));

    await waitFor(() => expect(screen.getByRole("tab", { name: "Report" })).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: "Board" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByLabelText("full screen")).toHaveTextContent("no");
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Board");
  });

  it("drops only its own request when a hidden space can't be shown", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    vi.mocked(getSessionSpaceChoices).mockResolvedValue([
      { ...BOARD, shown: true },
      { ...REPORT, shown: false },
    ]);
    vi.mocked(linkSpaceToSession).mockRejectedValue(new ApiError("Not found", 404, null));
    renderWithSpaces(<Rail conversationId="conv_1" />);
    fireEvent.click(await screen.findByRole("tab", { name: "Board" }));

    fireEvent.click(
      within(screen.getByRole("list", { name: "new items" })).getByRole("button", {
        name: "Report",
      }),
    );
    await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalled());
    await waitFor(() => expect(useSpaceRailRequest.getState().requested).toBeNull());
    expect(screen.queryByRole("tab", { name: "Report" })).toBeNull();
    expect(screen.getByRole("tab", { name: "Board" })).toHaveAttribute("aria-selected", "true");
  });

  it("shows a space the viewer chose while its hide was on its way, once the hide has settled", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD, REPORT]);
    let settleHide: (spaces: Space[]) => void = () => undefined;
    vi.mocked(linkSpaceToSession)
      .mockReturnValueOnce(
        new Promise<Space[]>((resolve) => {
          settleHide = resolve;
        }),
      )
      .mockResolvedValueOnce([BOARD, REPORT]);
    renderWithSpaces(<Rail conversationId="conv_1" />);
    await screen.findByRole("tab", { name: "Report" });

    fireEvent.click(hideTab("Report"));
    await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalledTimes(1));
    // The viewer shows Report again from the menu while the hide is still in flight.
    fireEvent.click(
      within(screen.getByRole("list", { name: "new items" })).getByRole("button", {
        name: "Report",
      }),
    );
    await act(async () => {
      await Promise.resolve();
    });
    // The show waits its turn behind the hide, so the server never sees them in the other order.
    expect(linkSpaceToSession).toHaveBeenCalledTimes(1);

    await act(async () => settleHide([BOARD]));
    await waitFor(() =>
      expect(linkSpaceToSession).toHaveBeenLastCalledWith("2", "conv_1", true, {
        handlesActions: false,
      }),
    );
    await waitFor(() => expect(screen.getByRole("tab", { name: "Report" })).toBeInTheDocument());
  });

  it("keeps a newer request when an older show fails", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    vi.mocked(getSessionSpaceChoices).mockResolvedValue([
      { ...BOARD, shown: true },
      { ...REPORT, shown: false },
    ]);
    let rejectShow: (error: Error) => void = () => undefined;
    vi.mocked(linkSpaceToSession).mockReturnValueOnce(
      new Promise<Space[]>((_resolve, reject) => {
        rejectShow = reject;
      }),
    );
    renderWithSpaces(<Rail conversationId="conv_1" />);
    fireEvent.click(await screen.findByRole("tab", { name: "Board" }));
    const menu = within(screen.getByRole("list", { name: "new items" }));

    fireEvent.click(menu.getByRole("button", { name: "Report" }));
    await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalledTimes(1));
    // The viewer asks for Board while Report's show is still on its way, then Report's fails.
    fireEvent.click(menu.getByRole("button", { name: "Board" }));
    await act(async () => rejectShow(new ApiError("Not found", 404, null)));

    expect(useSpaceRailRequest.getState().requested?.key).toBe("space:1");
  });

  it("does not show a space the URL named once the viewer has navigated away", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    let answer: (spaces: Space[]) => void = () => undefined;
    vi.mocked(linkSpaceToSession).mockReturnValue(
      new Promise<Space[]>((resolve) => {
        answer = resolve;
      }),
    );
    let navigate: ((url: string) => void) | null = null;
    function CaptureNavigate() {
      const go = useNavigate();
      useEffect(() => {
        navigate = (url: string) => go(url);
      }, [go]);
      return null;
    }
    renderWithSpaces(
      <>
        <Rail conversationId="conv_1" />
        <CaptureNavigate />
      </>,
      { path: "/c/conv_1?space=2" },
    );
    await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalled());

    // Back to the session without the space, before the show request answers.
    act(() => navigate!("/c/conv_1"));
    await act(async () => answer([BOARD, REPORT]));
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(/^\/c\/conv_1$/),
    );
    expect(screen.getByLabelText("full screen")).toHaveTextContent("no");
  });

  it("leaves the session showing when the URL names a space the viewer can't read", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    vi.mocked(linkSpaceToSession).mockRejectedValue(new ApiError("Not found", 404, null));
    // The opening screen for the space waits on the session showing it, which it never will.
    beginSpaceOpening("9", "Unreadable");
    renderWithSpaces(<Rail conversationId="conv_1" />, { path: "/c/conv_1?space=9" });

    await waitFor(() =>
      expect(linkSpaceToSession).toHaveBeenCalledWith("9", "conv_1", true, {
        handlesActions: false,
      }),
    );
    expect(screen.getByLabelText("full screen")).toHaveTextContent("no");
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("none");
    await waitFor(() => expect(useSpaceRailRequest.getState().opening).toBeNull());
  });

  it("takes a request for its session once the tab exists, and opens the panel", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([]);
    const onReveal = vi.fn();
    const { queryClient } = renderWithSpaces(<Rail conversationId="conv_1" onReveal={onReveal} />);
    act(() => requestSpaceRailTab("other", "space:1"));
    act(() => requestSpaceRailTab("conv_1", "space:1"));
    await waitFor(() => expect(getSessionSpaces).toHaveBeenCalled());
    expect(onReveal).not.toHaveBeenCalled();

    act(() => queryClient.setQueryData(["spaces", "session", "conv_1"], [BOARD]));
    await waitFor(() => expect(onReveal).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Board");
  });

  it("switches to a requested tab again when the panel didn't stay on it, then lets the request go", async () => {
    let calls = 0;
    const onShow = vi.fn(() => {
      calls += 1;
      return calls > 1;
    });
    renderWithSpaces(<Rail conversationId="conv_1" onShow={onShow} />);
    await screen.findByRole("tab", { name: "Report" });

    vi.useFakeTimers();
    try {
      act(() => requestSpaceRailTab("conv_1", "space:2"));
      expect(onShow).toHaveBeenCalledTimes(2);
      expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Report");
      // Kept a moment in case the panel is switched away again, then let go.
      expect(useSpaceRailRequest.getState().requested).not.toBeNull();
      act(() => vi.advanceTimersByTime(2000));
      expect(useSpaceRailRequest.getState().requested).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("opens a requested tab in full screen and leaves it on request", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" />);
    await screen.findByRole("tab", { name: "Board" });

    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    expect(screen.getByLabelText("full screen")).toHaveTextContent("yes");
    // In full screen the space's controls move into the panel's bar.
    expect(within(screen.getByLabelText("bar")).getByTestId("space-controls")).toBeInTheDocument();

    act(() => exitSpaceRailFullScreen("other"));
    expect(screen.getByLabelText("full screen")).toHaveTextContent("yes");
    act(() => exitSpaceRailFullScreen("conv_1"));
    expect(screen.getByLabelText("full screen")).toHaveTextContent("no");
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Board");
  });

  it("remembers the session's selected tab", async () => {
    const { unmount } = renderWithSpaces(<Rail conversationId="conv_1" />);
    fireEvent.click(await screen.findByRole("tab", { name: "Report" }));
    unmount();

    renderWithSpaces(<Rail conversationId="conv_1" />);
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Report" })).toHaveAttribute("aria-selected", "true"),
    );
  });

  it("shows the next tab when the selected space goes, leaving full screen", async () => {
    const { queryClient } = renderWithSpaces(<Rail conversationId="conv_1" />);
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    expect(screen.getByLabelText("full screen")).toHaveTextContent("yes");

    // Deleted, or no longer shared or shown here.
    act(() => queryClient.setQueryData(["spaces", "session", "conv_1"], [REPORT]));
    await waitFor(() =>
      expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Report"),
    );
    expect(screen.getByLabelText("full screen")).toHaveTextContent("no");
  });

  it("keeps the tab order when a space is shown again", async () => {
    const { queryClient } = renderWithSpaces(<Rail conversationId="conv_1" />);
    await screen.findByRole("tab", { name: "Board" });
    // The server lists a space shown again last.
    act(() => queryClient.setQueryData(["spaces", "session", "conv_1"], [REPORT, BOARD]));
    expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual(["Board", "Report"]);
  });

  it("opens the space the URL names full screen, and drops the name on leaving it", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" />, { path: "/c/conv_1?space=2" });
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Report");

    act(() => exitSpaceRailFullScreen("conv_1"));
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(/^\/c\/conv_1$/),
    );
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("2")).toBe(false);
  });

  it("remembers desktop full-screen toggles per space without clearing on unmount or session switch", async () => {
    const { rerender, unmount } = renderWithSpaces(<Rail conversationId="conv_1" />, {
      path: "/c/conv_1?space=2",
    });
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    // Opening the link's full screen view is not a choice: nothing is remembered for it.
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("2")).toBeUndefined();
    expect(
      useSpaceRailRequest.getState().fullScreenBySessionSpace.get(sessionSpaceKey("conv_1", "2")),
    ).toBeUndefined();

    // Leaving full screen remembers docked mode for space 2 alone.
    fireEvent.click(screen.getByRole("button", { name: "Toggle panel full screen" }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("no"));
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("2")).toBe(false);
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("1")).toBeUndefined();

    // Toggling space 1 to full screen does not overwrite space 2's remembered docked mode.
    fireEvent.click(screen.getByRole("tab", { name: "Board" }));
    fireEvent.click(screen.getByRole("button", { name: "Toggle panel full screen" }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("1")).toBe(true);
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("2")).toBe(false);

    // Switching sessions or unmounting leaves both true and false remembered modes intact.
    rerender(<Rail conversationId="conv_2" />);
    unmount();
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("1")).toBe(true);
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("2")).toBe(false);
  });

  it("records a re-entry made while the request that opened the space is still pending", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" />, { path: "/c/conv_1?space=2" });
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    // The URL's request has been satisfied, and is still pending for its grace period.
    expect(useSpaceRailRequest.getState().requested).not.toBeNull();

    act(() => exitSpaceRailFullScreen("conv_1"));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("no"));
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("2")).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Toggle panel full screen" }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("2")).toBe(true);
    expect(
      useSpaceRailRequest.getState().fullScreenBySessionSpace.get(sessionSpaceKey("conv_1", "2")),
    ).toMatchObject({ fullScreen: true });
  });

  it("opens a session with its space in the mode that session remembers, and remembers each toggle per session", async () => {
    // The same space, last viewed full screen in conv_1 and docked in conv_2.
    const first = renderWithSpaces(<Rail conversationId="conv_1" />, { path: "/c/conv_1" });
    await screen.findByRole("tab", { name: "Board" });
    fireEvent.click(screen.getByRole("tab", { name: "Board" }));
    fireEvent.click(screen.getByRole("button", { name: "Toggle panel full screen" }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    first.unmount();

    const second = renderWithSpaces(<Rail conversationId="conv_2" />, { path: "/c/conv_2" });
    await screen.findByRole("tab", { name: "Board" });
    fireEvent.click(screen.getByRole("tab", { name: "Board" }));
    second.unmount();

    // Opening conv_2 again: its own remembered mode, docked, is used, not the full screen one.
    const docked = renderWithSpaces(<Rail conversationId="conv_2" initiallyShowing />, {
      path: "/c/conv_2",
    });
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Board" })).toHaveAttribute("aria-selected", "true"),
    );
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("no"));
    // Opening the session did not rewrite the space's own remembered mode.
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("1")).toBe(true);

    // A toggle in conv_2 is remembered for conv_2 and for the space, and conv_1 keeps its own.
    fireEvent.click(screen.getByRole("button", { name: "Toggle panel full screen" }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    const sessionSpaces = useSpaceRailRequest.getState().fullScreenBySessionSpace;
    expect(sessionSpaces.get(sessionSpaceKey("conv_2", "1"))).toMatchObject({
      sessionId: "conv_2",
      spaceId: "1",
      fullScreen: true,
    });
    expect(sessionSpaces.get(sessionSpaceKey("conv_1", "1"))?.fullScreen).toBe(true);
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("1")).toBe(true);
    docked.unmount();

    renderWithSpaces(<Rail conversationId="conv_1" initiallyShowing />, { path: "/c/conv_1" });
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
  });

  it("applies a session's remembered mode once its spaces load after a failed first load", async () => {
    rememberSpaceFullScreenInSession("conv_2", "1", true);
    saveSessionWorkspaceState("conv_2", { selectedSpaceKey: "space:1" });
    // The real list request runs; the server fails it first, then answers once it is back.
    const actual = await vi.importActual<typeof SpaceApiModule>("@/spaces/api/spaceApi");
    vi.mocked(getSessionSpaces).mockImplementation(actual.getSessionSpaces);
    let serverBack = false;
    sessionSpacesFetch.answer = async () =>
      serverBack
        ? new Response(JSON.stringify({ items: [BOARD] }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          })
        : new Response(JSON.stringify({ message: "Spaces are unavailable." }), {
            status: 500,
            headers: { "Content-Type": "application/json" },
          });
    onTestFinished(() => {
      sessionSpacesFetch.answer = null;
    });

    const { queryClient } = renderWithSpaces(<Rail conversationId="conv_2" initiallyShowing />, {
      path: "/c/conv_2",
    });
    // The first load failed and the panel has shown that: no tab yet, and the remembered mode is
    // still to be applied.
    await waitFor(() =>
      expect(queryClient.getQueryState(sessionSpacesKey("conv_2"))?.status).toBe("error"),
    );
    expect(screen.queryByRole("tab", { name: "Board" })).toBeNull();
    expect(screen.getByLabelText("full screen")).toHaveTextContent("no");

    // The next load of the session's spaces succeeds, and the remembered full screen applies.
    serverBack = true;
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: sessionSpacesKey("conv_2") });
    });
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Board" })).toHaveAttribute("aria-selected", "true"),
    );
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
  });

  it("exits maximized mode when a docked space open is requested while another tab is maximized", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" />, { path: "/c/conv_1" });
    await screen.findByRole("tab", { name: "Board" });
    fireEvent.click(screen.getByRole("button", { name: "Toggle panel full screen" }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));

    act(() => requestSpaceRailTab("conv_1", "space:2", { maximize: false }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("no"));
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Report");
  });

  it("preserves maximization for a space-tab request without maximize options", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" />, { path: "/c/conv_1" });
    await screen.findByRole("tab", { name: "Board" });
    fireEvent.click(screen.getByRole("button", { name: "Toggle panel full screen" }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));

    act(() => requestSpaceRailTab("conv_1", "space:2"));
    await waitFor(() =>
      expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Report"),
    );
    expect(screen.getByLabelText("full screen")).toHaveTextContent("yes");
  });

  it("names the space in the URL while it fills the screen", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" />, { path: "/c/conv_1" });
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=1"),
    );
    expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe("1");
  });

  it("covers the session with a requested space on a phone", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" mobile />);
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByText("shows Board")).toBeInTheDocument();
    // Its controls sit in the drawer's header, beside Close.
    expect(within(drawer).getByRole("banner")).toContainElement(
      within(drawer).getByTestId("space-controls"),
    );

    fireEvent.click(within(drawer).getByRole("button", { name: "Show chat" }));
    expect(drawer).toHaveAttribute("data-state", "closed");
  });

  it("opens a phone ?space= URL without overwriting a remembered desktop docked mode", async () => {
    rememberSpaceFullScreen("1", false);
    renderWithSpaces(<Rail conversationId="conv_1" mobile />, { path: "/c/conv_1?space=1" });
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByText("shows Board")).toBeInTheDocument();
    expect(spaceOpensFullScreen("1")).toBe(false);
  });

  it("reports a space page view once per opening of the phone drawer, and none while it is closed", async () => {
    const events: OmnigentAnalyticsEvent[] = [];
    setOmnigentHostConfig({ analytics: (event) => events.push(event) });
    const spaceViews = () =>
      events.filter((event) => event.type === "page_view" && event.pageId === "spaces.panel")
        .length;
    try {
      renderWithSpaces(<Rail conversationId="conv_1" mobile />);
      await screen.findByRole("tab", { name: "Board" });
      expect(spaceViews()).toBe(0);

      act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
      const drawer = await screen.findByTestId("space-panel-drawer");
      await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
      expect(spaceViews()).toBe(1);

      fireEvent.click(within(drawer).getByRole("button", { name: "Show chat" }));
      expect(drawer).toHaveAttribute("data-state", "closed");
      expect(spaceViews()).toBe(1);
    } finally {
      setOmnigentHostConfig({});
    }
  });

  it("reports a desktop space page view only while the panel is open on the space", async () => {
    const events: OmnigentAnalyticsEvent[] = [];
    setOmnigentHostConfig({ analytics: (event) => events.push(event) });
    const spaceViews = () =>
      events.filter((event) => event.type === "page_view" && event.pageId === "spaces.panel")
        .length;
    try {
      // A session restored with its space tab selected, in a panel that is closed.
      const { rerender } = renderWithSpaces(<Rail conversationId="conv_1" panelOpen={false} />);
      await screen.findByRole("tab", { name: "Board" });
      act(() => requestSpaceRailTab("conv_1", "space:1"));
      await screen.findByText("shows Board");
      expect(spaceViews()).toBe(0);

      rerender(<Rail conversationId="conv_1" panelOpen />);
      expect(spaceViews()).toBe(1);

      rerender(<Rail conversationId="conv_1" panelOpen={false} />);
      expect(spaceViews()).toBe(1);
      rerender(<Rail conversationId="conv_1" panelOpen />);
      expect(spaceViews()).toBe(2);
    } finally {
      setOmnigentHostConfig({});
    }
  });

  it("keeps a full screen space full screen when the viewport narrows to a phone and widens back", async () => {
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_1" />, {
      path: "/c/conv_1",
    });
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=1"),
    );

    rerender(<Rail conversationId="conv_1" mobile />);
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByText("shows Board")).toBeInTheDocument();
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=1");

    rerender(<Rail conversationId="conv_1" />);
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    expect(screen.getByRole("region", { name: "content" })).toHaveTextContent("shows Board");
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=1");
    expect(useSpaceRailRequest.getState().fullScreenSpaceId).toBe("1");
  });

  it("keeps a phone's full screen space full screen when the viewport widens and narrows again", async () => {
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_1" mobile />, {
      path: "/c/conv_1?space=2",
    });
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByText("shows Report")).toBeInTheDocument();

    rerender(<Rail conversationId="conv_1" />);
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=2");

    rerender(<Rail conversationId="conv_1" mobile />);
    await waitFor(() =>
      expect(screen.getByTestId("space-panel-drawer")).toHaveAttribute("data-state", "open"),
    );
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=2");
  });

  it("doesn't bring back a full screen the viewer left before the viewport changed", async () => {
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_1" />, {
      path: "/c/conv_1",
    });
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    act(() => exitSpaceRailFullScreen("conv_1"));
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(/^\/c\/conv_1$/),
    );

    rerender(<Rail conversationId="conv_1" mobile />);
    await screen.findByRole("tab", { name: "Board" });
    expect(screen.getByTestId("space-panel-drawer")).toHaveAttribute("data-state", "closed");
    rerender(<Rail conversationId="conv_1" />);
    expect(screen.getByLabelText("full screen")).toHaveTextContent("no");
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/c\/conv_1$/);
  });

  it("opens the sheet again for a fresh request after the viewer closed it on a phone", async () => {
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_1" />, {
      path: "/c/conv_1",
    });
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));

    rerender(<Rail conversationId="conv_1" mobile />);
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    fireEvent.click(within(drawer).getByRole("button", { name: "Show chat" }));
    expect(drawer).toHaveAttribute("data-state", "closed");
    // Closing the sheet does not reopen it, and the URL no longer names the space.
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(/^\/c\/conv_1$/),
    );
    expect(drawer).toHaveAttribute("data-state", "closed");

    // A fresh request for the same space opens the sheet again and names it in the URL.
    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByText("shows Board")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=1"),
    );
  });

  it("keeps the sidebar when a phone's full screen request that keeps it carries to the desktop", async () => {
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_1" mobile />, {
      path: "/c/conv_1",
    });
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));

    rerender(<Rail conversationId="conv_1" />);
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=1");
  });

  it("carries a phone's sheet, opened by a plain request, over to the desktop", async () => {
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_1" />, { path: "/c/conv_1" });
    await screen.findByRole("tab", { name: "Board" });
    fireEvent.click(screen.getByRole("tab", { name: "Board" }));

    rerender(<Rail conversationId="conv_1" mobile />);
    act(() => requestSpaceRailTab("conv_1", "space:1"));
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));

    rerender(<Rail conversationId="conv_1" />);
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
  });

  it("carries a full screen the panel's own control started across a layout change", async () => {
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_1" />, {
      path: "/c/conv_1",
    });
    await screen.findByRole("tab", { name: "Board" });
    fireEvent.click(screen.getByRole("tab", { name: "Board" }));
    fireEvent.click(screen.getByRole("button", { name: "Toggle panel full screen" }));
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=1"),
    );

    rerender(<Rail conversationId="conv_1" mobile />);
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=1");

    rerender(<Rail conversationId="conv_1" />);
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=1");
  });

  it("stays out of full screen when the viewer closed the phone sheet before widening", async () => {
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_1" />, {
      path: "/c/conv_1",
    });
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("yes"));

    rerender(<Rail conversationId="conv_1" mobile />);
    const sheet = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(sheet).toHaveAttribute("data-state", "open"));
    fireEvent.click(within(sheet).getByRole("button", { name: "Show chat" }));
    expect(sheet).toHaveAttribute("data-state", "closed");

    rerender(<Rail conversationId="conv_1" />);
    await waitFor(() => expect(screen.getByLabelText("full screen")).toHaveTextContent("no"));
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/c\/conv_1$/);

    // Narrowing again does not bring back the sheet the viewer closed.
    rerender(<Rail conversationId="conv_1" mobile />);
    const sheetAgain = await screen.findByTestId("space-panel-drawer");
    expect(sheetAgain).toHaveAttribute("data-state", "closed");
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/c\/conv_1$/);
  });

  it("doesn't mount a phone's restored space until the viewer opens it", async () => {
    saveSessionWorkspaceState("conv_lazy", { selectedSpaceKey: "space:1" });
    renderWithSpaces(<Rail conversationId="conv_lazy" mobile />);
    await screen.findByRole("tab", { name: "Board" });
    const drawer = screen.getByTestId("space-panel-drawer");
    expect(drawer).toHaveAttribute("data-state", "closed");
    expect(screen.queryByText("shows Board")).toBeNull();

    act(() => requestSpaceRailTab("conv_lazy", "space:1", { maximize: true }));
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByText("shows Board")).toBeInTheDocument();
  });

  it("keeps a phone's opened space as the same page once the viewer shows the chat", async () => {
    renderWithSpaces(<Rail conversationId="conv_keep" mobile />);
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_keep", "space:1", { maximize: true }));
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    const view = within(drawer).getByText("shows Board");

    fireEvent.click(within(drawer).getByRole("button", { name: "Show chat" }));
    expect(drawer).toHaveAttribute("data-state", "closed");
    expect(within(drawer).getByText("shows Board")).toBe(view);

    act(() => requestSpaceRailTab("conv_keep", "space:1", { maximize: true }));
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    // The same node: a remount would have built a new one.
    expect(within(drawer).getByText("shows Board")).toBe(view);
  });

  it("drops a phone's kept space when the viewer opens another space", async () => {
    renderWithSpaces(<Rail conversationId="conv_other" mobile />);
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_other", "space:1", { maximize: true }));
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    fireEvent.click(within(drawer).getByRole("button", { name: "Show chat" }));

    act(() => requestSpaceRailTab("conv_other", "space:2", { maximize: true }));
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByText("shows Report")).toBeInTheDocument();
    expect(within(drawer).queryByText("shows Board")).toBeNull();
    const report = within(drawer).getByText("shows Report");
    fireEvent.click(within(drawer).getByRole("button", { name: "Show chat" }));

    act(() => requestSpaceRailTab("conv_other", "space:2", { maximize: true }));
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByText("shows Report")).toBe(report);
  });

  it("drops a phone's kept space when the panel switches to another session", async () => {
    // Session B's spaces are cached, so its selection is known in the switching render itself.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    act(() => queryClient.setQueryData(sessionSpacesKey("conv_switch_b"), [BOARD]));
    saveSessionWorkspaceState("conv_switch_b", { selectedSpaceKey: "space:1" });
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_switch_a" mobile />, {
      queryClient,
    });
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_switch_a", "space:1", { maximize: true }));
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    const viewA = within(drawer).getByText("shows Board");
    fireEvent.click(within(drawer).getByRole("button", { name: "Show chat" }));

    rerender(<Rail conversationId="conv_switch_b" mobile />);
    expect(screen.getByRole("tab", { name: "Board" })).toBeInTheDocument();
    expect(drawer).toHaveAttribute("data-state", "closed");
    expect(screen.queryByText("shows Board")).toBeNull();

    act(() => requestSpaceRailTab("conv_switch_b", "space:1", { maximize: true }));
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByText("shows Board")).not.toBe(viewA);
  });

  it("reopens the session composer's sheet from a badge in the phone's space header", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" mobile />);
    await screen.findByRole("tab", { name: "Board" });
    act(() => requestSpaceRailTab("conv_1", "space:1", { maximize: true }));
    const drawer = await screen.findByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    act(() => useSpaceRailRequest.setState({ fullScreenSpaceId: "1" }));
    const header = within(drawer).getByRole("banner");
    expect(within(header).queryByRole("button", { name: /Draft|Couldn’t send/ })).toBeNull();

    // Reply opened the sheet and the viewer folded it away, leaving a draft.
    act(() => setSessionDraft("conv_1", { text: "Make it bars", files: [] }));
    fireEvent.click(within(header).getByRole("button", { name: "Draft" }));
    expect(useSpaceComposerDock.getState()).toMatchObject({
      sessionId: "conv_1",
      spaceId: "1",
      open: true,
    });

    // A send whose upload is parked shows there too, once the sheet is closed.
    act(() => useSpaceComposerDock.setState({ open: false }));
    act(() =>
      conversationRegistry.acquire("conv_1").setState({
        failedUploads: [{ tempId: "t1", content: [] }],
      }),
    );
    expect(within(header).getByRole("button", { name: "Couldn’t send" })).toBeInTheDocument();
    act(() => {
      conversationRegistry.acquire("conv_1").setState({ failedUploads: [] });
      clearSessionDrafts();
      resetSpaceComposerDock();
    });
  });

  it("offers viewers who can't edit the session no New space, but lets them close their own tabs", async () => {
    vi.mocked(linkSpaceToSession).mockResolvedValue([REPORT]);
    renderWithSpaces(<Rail conversationId="conv_1" readOnly />);
    await screen.findByRole("tab", { name: "Board" });
    // No New space for a viewer who can't edit; the spaces beside it can still be brought back.
    expect(
      within(screen.getByRole("list", { name: "new items" })).queryByRole("button", {
        name: "Space",
      }),
    ).toBeNull();
    // The tab is on the viewer's own shelf, so closing it only hides it for them.
    fireEvent.click(hideTab("Board"));
    await waitFor(() =>
      expect(linkSpaceToSession).toHaveBeenCalledWith(BOARD.id, "conv_1", false, {
        handlesActions: true,
      }),
    );
    await waitFor(() => expect(screen.queryByRole("tab", { name: "Board" })).toBeNull());
  });

  it("shows nothing while the server has no spaces", () => {
    renderWithSpaces(<Rail conversationId="conv_1" />, { info: SERVER_INFO_OFFLINE_FALLBACK });
    expect(screen.queryByRole("tab")).toBeNull();
    expect(getSessionSpaces).not.toHaveBeenCalled();
  });
});

describe("New space tab", () => {
  it("builds the described space in this session and replaces itself with its tab", async () => {
    const created = spaceFixture({ id: "3", name: "Incident tracker", published_revision: null });
    vi.mocked(createSpace).mockResolvedValue(created);
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT, created]);
    vi.mocked(openSpaceSession).mockResolvedValue("sent");
    renderWithSpaces(<Rail conversationId="conv_1" />);

    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    expect(await screen.findByRole("tab", { name: "New space" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    const content = screen.getByRole("region", { name: "content" });
    fireEvent.change(within(content).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "An incident tracker for my team" },
    });
    fireEvent.click(within(content).getByRole("button", { name: "Build" }));

    await waitFor(() => expect(openSpaceSession).toHaveBeenCalled());
    expect(createSpace).toHaveBeenCalledWith("An incident tracker for my team", undefined, {
      source: "session_rail",
    });
    expect(linkSpaceToSession).toHaveBeenCalledWith("3", "conv_1", true, { handlesActions: true });
    const [space, message, , options] = vi.mocked(openSpaceSession).mock.calls[0];
    expect(space).toBe(created);
    expect(message).toMatch(/An incident tracker for my team$/);
    expect(options).toMatchObject({ deliver: true, reveal: false, railSessionId: "conv_1" });
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Incident tracker" })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    expect(screen.queryByRole("tab", { name: "New space" })).toBeNull();
  });

  it("shows a space made from a shared template beside this session, in its tab", async () => {
    const created = spaceFixture({ id: "9", name: "Onboarding course" });
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([
      { id: "course", name: "Onboarding course", owner_email: "alice@example.com" },
    ]);
    vi.mocked(createSpaceFromTemplate).mockResolvedValue(created);
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT, created]);
    renderWithSpaces(<Rail conversationId="conv_1" />);

    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    const content = await screen.findByRole("region", { name: "content" });
    fireEvent.click(await within(content).findByRole("button", { name: "Onboarding course" }));

    await waitFor(() =>
      expect(linkSpaceToSession).toHaveBeenCalledWith("9", "conv_1", true, {
        handlesActions: true,
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Onboarding course" })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    expect(screen.queryByRole("tab", { name: "New space" })).toBeNull();
    expect(screen.getByRole("status", { name: "location" })).not.toHaveTextContent("/space/9");
  });

  it("tries only the session link again after it fails, not the creation", async () => {
    const created = spaceFixture({ id: "9", name: "Onboarding course" });
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([
      { id: "course", name: "Onboarding course", owner_email: "alice@example.com" },
    ]);
    vi.mocked(createSpaceFromTemplate).mockResolvedValue(created);
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT, created]);
    renderWithSpaces(<Rail conversationId="conv_1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    const content = await screen.findByRole("region", { name: "content" });
    const card = await within(content).findByRole("button", { name: "Onboarding course" });
    vi.mocked(linkSpaceToSession).mockRejectedValueOnce(new Error("Link failed"));

    fireEvent.click(card);
    fireEvent.click(await within(content).findByRole("button", { name: /try again|retry/i }));

    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Onboarding course" })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    expect(createSpaceFromTemplate).toHaveBeenCalledTimes(1);
    expect(
      vi.mocked(linkSpaceToSession).mock.calls.filter(([id]) => id === "9").length,
    ).toBeGreaterThanOrEqual(2);
  });

  it.each(["link", "send"] as const)(
    "tries a build whose %s failed again with the space it already made",
    async (failing) => {
      const created = spaceFixture({
        id: "3",
        name: "Incident tracker",
        published_revision: null,
      });
      vi.mocked(createSpace).mockResolvedValue(created);
      vi.mocked(deleteSpace).mockResolvedValue(undefined);
      vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT, created]);
      vi.mocked(openSpaceSession).mockResolvedValue("sent");
      if (failing === "link") {
        vi.mocked(linkSpaceToSession).mockRejectedValueOnce(new Error("Link failed"));
      } else {
        vi.mocked(openSpaceSession).mockRejectedValueOnce(new Error("Send failed"));
      }
      renderWithSpaces(<Rail conversationId="conv_1" />);

      fireEvent.click(await screen.findByRole("button", { name: "Space" }));
      const content = await screen.findByRole("region", { name: "content" });
      fireEvent.change(within(content).getByRole("textbox", { name: "Describe the space" }), {
        target: { value: "An incident tracker for my team" },
      });
      fireEvent.click(within(content).getByRole("button", { name: "Build" }));
      expect(
        await within(content).findByText(failing === "link" ? "Link failed" : "Send failed"),
      ).toBeVisible();

      fireEvent.click(within(content).getByRole("button", { name: "Build" }));
      await waitFor(() =>
        expect(screen.getByRole("tab", { name: "Incident tracker" })).toHaveAttribute(
          "aria-selected",
          "true",
        ),
      );
      // One space, finished on the second try; nothing left behind to delete.
      expect(createSpace).toHaveBeenCalledTimes(1);
      expect(deleteSpace).not.toHaveBeenCalled();
    },
  );

  it("deletes the space a failed build made when the draft is cancelled", async () => {
    const created = spaceFixture({ id: "3", name: "Incident tracker", published_revision: null });
    vi.mocked(createSpace).mockResolvedValue(created);
    vi.mocked(deleteSpace).mockResolvedValue(undefined);
    vi.mocked(linkSpaceToSession).mockRejectedValueOnce(new Error("Link failed"));
    renderWithSpaces(<Rail conversationId="conv_1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    const content = await screen.findByRole("region", { name: "content" });
    fireEvent.change(within(content).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "An incident tracker for my team" },
    });
    fireEvent.click(within(content).getByRole("button", { name: "Build" }));
    expect(await within(content).findByText("Link failed")).toBeVisible();
    fireEvent.click(within(content).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith("3"));
  });

  it.each([
    ["Cancel", "cancel"],
    ["a build with a changed description", "rebuild"],
  ])(
    "keeps a space whose build message may have reached the session on %s",
    async (_label, step) => {
      const created = spaceFixture({
        id: "3",
        name: "Incident tracker",
        published_revision: null,
      });
      const next = spaceFixture({ id: "4", name: "Release tracker", published_revision: null });
      vi.mocked(createSpace).mockResolvedValueOnce(created);
      vi.mocked(deleteSpace).mockResolvedValue(undefined);
      vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT, created]);
      // Sent, but the answer was lost: the session may be building it.
      const { DeliveryFailed } = await vi.importActual<typeof SpaceSessionModule>(
        "@/spaces/host/spaceSession",
      );
      vi.mocked(openSpaceSession).mockRejectedValueOnce(
        new DeliveryFailed("UNAVAILABLE", "This session may not have got the request", false),
      );
      renderWithSpaces(<Rail conversationId="conv_1" />);
      fireEvent.click(await screen.findByRole("button", { name: "Space" }));
      const content = await screen.findByRole("region", { name: "content" });
      const box = within(content).getByRole("textbox", { name: "Describe the space" });
      fireEvent.change(box, { target: { value: "An incident tracker for my team" } });
      fireEvent.click(within(content).getByRole("button", { name: "Build" }));
      expect(await within(content).findByText(/may not have got the request/)).toBeVisible();
      if (step === "cancel") {
        fireEvent.click(within(content).getByRole("button", { name: "Cancel" }));
      } else {
        vi.mocked(createSpace).mockResolvedValueOnce(next);
        vi.mocked(openSpaceSession).mockResolvedValueOnce("sent");
        fireEvent.change(box, { target: { value: "A release tracker" } });
        fireEvent.click(within(content).getByRole("button", { name: "Build" }));
        await waitFor(() => expect(createSpace).toHaveBeenCalledTimes(2));
      }
      await act(async () => {});
      expect(deleteSpace).not.toHaveBeenCalledWith("3");
    },
  );

  it("still deletes a space whose build message the session refused", async () => {
    const created = spaceFixture({ id: "3", name: "Incident tracker", published_revision: null });
    vi.mocked(createSpace).mockResolvedValue(created);
    vi.mocked(deleteSpace).mockResolvedValue(undefined);
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT, created]);
    const { DeliveryFailed } = await vi.importActual<typeof SpaceSessionModule>(
      "@/spaces/host/spaceSession",
    );
    vi.mocked(openSpaceSession).mockRejectedValueOnce(
      new DeliveryFailed("UNAVAILABLE", "This session did not get the request", true),
    );
    renderWithSpaces(<Rail conversationId="conv_1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    const content = await screen.findByRole("region", { name: "content" });
    fireEvent.change(within(content).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "An incident tracker for my team" },
    });
    fireEvent.click(within(content).getByRole("button", { name: "Build" }));
    expect(await within(content).findByText(/did not get the request/)).toBeVisible();
    fireEvent.click(within(content).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith("3"));
  });

  it("keeps each session's draft and unfinished build its own", async () => {
    const madeInA = spaceFixture({ id: "3", name: "Tracker A", published_revision: null });
    const madeInB = spaceFixture({ id: "4", name: "Tracker B", published_revision: null });
    vi.mocked(createSpace).mockResolvedValueOnce(madeInA).mockResolvedValueOnce(madeInB);
    vi.mocked(deleteSpace).mockResolvedValue(undefined);
    vi.mocked(linkSpaceToSession).mockRejectedValue(new Error("Link failed"));
    // Both sessions have New space open, so switching keeps the same tab selected.
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_b" />);
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    await screen.findByRole("textbox", { name: "Describe the space" });
    rerender(<Rail conversationId="conv_a" />);
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    let content = await screen.findByRole("region", { name: "content" });
    fireEvent.change(within(content).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "A tracker" },
    });
    fireEvent.click(within(content).getByRole("button", { name: "Build" }));
    expect(await within(content).findByText("Link failed")).toBeVisible();

    rerender(<Rail conversationId="conv_b" />);
    content = await screen.findByRole("region", { name: "content" });
    const box = within(content).getByRole("textbox", { name: "Describe the space" });
    // B starts with its own empty draft, not A's text.
    expect(box).toHaveValue("");
    fireEvent.change(box, { target: { value: "A tracker" } });
    fireEvent.click(within(content).getByRole("button", { name: "Build" }));
    expect(await within(content).findByText("Link failed")).toBeVisible();
    // B made its own space; A's unfinished one is neither reused nor deleted.
    expect(createSpace).toHaveBeenCalledTimes(2);
    expect(deleteSpace).not.toHaveBeenCalled();

    rerender(<Rail conversationId="conv_a" />);
    content = await screen.findByRole("region", { name: "content" });
    expect(within(content).getByRole("textbox", { name: "Describe the space" })).toHaveValue(
      "A tracker",
    );
    // Back in A, Try again reuses A's space rather than make a third.
    fireEvent.click(within(content).getByRole("button", { name: "Build" }));
    expect(await within(content).findByText("Link failed")).toBeVisible();
    expect(createSpace).toHaveBeenCalledTimes(2);
    expect(vi.mocked(linkSpaceToSession).mock.calls.at(-1)?.[0]).toBe(madeInA.id);
    // And Cancel there deletes A's space, leaving B's alone.
    fireEvent.click(within(content).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith(madeInA.id));
    expect(deleteSpace).not.toHaveBeenCalledWith(madeInB.id);
  });

  it.each(["Cancel", "closing the tab"])(
    "deletes, without linking or sending, a space whose create finishes after %s",
    async (how) => {
      const created = spaceFixture({
        id: "3",
        name: "Incident tracker",
        published_revision: null,
      });
      let finishCreate: (space: Space) => void = () => {};
      vi.mocked(createSpace).mockReturnValue(
        new Promise<Space>((resolve) => {
          finishCreate = resolve;
        }),
      );
      vi.mocked(deleteSpace).mockResolvedValue(undefined);
      renderWithSpaces(<Rail conversationId="conv_1" />);
      fireEvent.click(await screen.findByRole("button", { name: "Space" }));
      const content = await screen.findByRole("region", { name: "content" });
      fireEvent.change(within(content).getByRole("textbox", { name: "Describe the space" }), {
        target: { value: "An incident tracker for my team" },
      });
      fireEvent.click(within(content).getByRole("button", { name: "Build" }));
      await waitFor(() => expect(createSpace).toHaveBeenCalled());
      if (how === "Cancel")
        fireEvent.click(within(content).getByRole("button", { name: "Cancel" }));
      else fireEvent.click(screen.getByRole("button", { name: "Close New space" }));
      finishCreate(created);
      await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith("3"));
      expect(linkSpaceToSession).not.toHaveBeenCalled();
      expect(openSpaceSession).not.toHaveBeenCalled();
      expect(screen.queryByRole("tab", { name: "Incident tracker" })).toBeNull();
    },
  );

  it("deletes a space whose create finishes after Cancel in a pane remounted meanwhile", async () => {
    const created = spaceFixture({ id: "3", name: "Incident tracker", published_revision: null });
    let finishCreate: (space: Space) => void = () => {};
    vi.mocked(createSpace).mockReturnValue(
      new Promise<Space>((resolve) => {
        finishCreate = resolve;
      }),
    );
    vi.mocked(deleteSpace).mockResolvedValue(undefined);
    const { rerender } = renderWithSpaces(<Rail conversationId="conv_b" />);
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    await screen.findByRole("textbox", { name: "Describe the space" });
    rerender(<Rail conversationId="conv_a" />);
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    let content = await screen.findByRole("region", { name: "content" });
    fireEvent.change(within(content).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "An incident tracker for my team" },
    });
    fireEvent.click(within(content).getByRole("button", { name: "Build" }));
    await waitFor(() => expect(createSpace).toHaveBeenCalled());

    // Away and back: the pane is a new one, but Cancel still ends the build it started.
    rerender(<Rail conversationId="conv_b" />);
    await screen.findByRole("textbox", { name: "Describe the space" });
    rerender(<Rail conversationId="conv_a" />);
    content = await screen.findByRole("region", { name: "content" });
    fireEvent.click(within(content).getByRole("button", { name: "Cancel" }));
    finishCreate(created);

    await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith("3"));
    expect(linkSpaceToSession).not.toHaveBeenCalled();
    expect(openSpaceSession).not.toHaveBeenCalled();
  });

  it("deletes the space when its build message, on its way at Cancel, is refused", async () => {
    const created = spaceFixture({ id: "3", name: "Incident tracker", published_revision: null });
    vi.mocked(createSpace).mockResolvedValue(created);
    vi.mocked(deleteSpace).mockResolvedValue(undefined);
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT, created]);
    const { DeliveryFailed } = await vi.importActual<typeof SpaceSessionModule>(
      "@/spaces/host/spaceSession",
    );
    let refuse: (error: unknown) => void = () => {};
    vi.mocked(openSpaceSession).mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        refuse = reject;
      }),
    );
    renderWithSpaces(<Rail conversationId="conv_1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    const content = await screen.findByRole("region", { name: "content" });
    fireEvent.change(within(content).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "An incident tracker for my team" },
    });
    fireEvent.click(within(content).getByRole("button", { name: "Build" }));
    await waitFor(() => expect(openSpaceSession).toHaveBeenCalled());
    fireEvent.click(within(content).getByRole("button", { name: "Cancel" }));
    // On its way: Cancel can't take it back yet.
    expect(deleteSpace).not.toHaveBeenCalled();

    refuse(new DeliveryFailed("UNAVAILABLE", "This session did not get the request", true));

    await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith("3"));
  });

  it("keeps a space whose build is still on its way after Cancel and a reopened form", async () => {
    const created = spaceFixture({ id: "3", name: "Incident tracker", published_revision: null });
    vi.mocked(createSpace).mockResolvedValue(created);
    vi.mocked(deleteSpace).mockResolvedValue(undefined);
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD, REPORT, created]);
    let deliver: (value: "sent") => void = () => {};
    vi.mocked(openSpaceSession).mockReturnValueOnce(
      new Promise((resolve) => {
        deliver = resolve;
      }),
    );
    renderWithSpaces(<Rail conversationId="conv_1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    let content = await screen.findByRole("region", { name: "content" });
    fireEvent.change(within(content).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "An incident tracker for my team" },
    });
    fireEvent.click(within(content).getByRole("button", { name: "Build" }));
    await waitFor(() => expect(openSpaceSession).toHaveBeenCalledTimes(1));
    fireEvent.click(within(content).getByRole("button", { name: "Cancel" }));

    // Reopened, and another build asked for while the first is still on its way.
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    content = await screen.findByRole("region", { name: "content" });
    fireEvent.change(within(content).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "A release dashboard" },
    });
    fireEvent.click(within(content).getByRole("button", { name: "Build" }));
    expect(await within(content).findByText(/still being sent/)).toBeVisible();
    deliver("sent");

    await waitFor(() => expect(openSpaceSession).toHaveBeenCalledTimes(1));
    // The session may be building the first space: it is kept, and sent only once.
    expect(deleteSpace).not.toHaveBeenCalled();
    expect(createSpace).toHaveBeenCalledTimes(1);
  });

  it("closes without building on Cancel", async () => {
    renderWithSpaces(<Rail conversationId="conv_1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Space" }));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("tab", { name: "New space" })).toBeNull();
    expect(createSpace).not.toHaveBeenCalled();
  });
});

describe("the space beside New session", () => {
  it("shows the space New session starts from, docked or full screen", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    let setSidebar!: (open: boolean) => void;
    function Panel() {
      const [sidebarOpen, setSidebarOpen] = useState(false);
      setSidebar = setSidebarOpen;
      return <SpaceNewSessionPanel active sidebarOpen={sidebarOpen} onOpenSidebar={vi.fn()} />;
    }
    renderWithSpaces(<Panel />, {
      path: "/?space_start=1",
    });

    const panel = await screen.findByRole("complementary", { name: "Board" });
    const toolbar = within(panel).getByRole("toolbar", { name: "Board tabs" });
    expect(panel).not.toHaveAttribute("data-maximized");
    expect(toolbar).not.toHaveClass("traffic-light-clearance");
    expect(within(panel).getByText("shows Board")).toBeInTheDocument();

    fireEvent.click(within(panel).getByRole("button", { name: "Full screen" }));
    expect(panel).toHaveAttribute("data-maximized", "true");
    // Full screen with the sidebar collapsed reaches the top-left window corner, so the bar
    // clears macOS window controls and the title-bar cluster.
    expect(toolbar).toHaveClass("traffic-light-clearance");
    // The bar covers the header, so it offers the sidebar and moves the controls in.
    expect(within(panel).getByRole("button", { name: "Open sidebar" })).toBeInTheDocument();
    expect(
      within(screen.getByTestId("space-toolbar-slot")).getByTestId("space-controls"),
    ).toBeInTheDocument();

    // Expanding the sidebar moves the panel right of it, so no clearance is needed.
    act(() => setSidebar(true));
    expect(toolbar).not.toHaveClass("traffic-light-clearance");
    act(() => setSidebar(false));
    expect(toolbar).toHaveClass("traffic-light-clearance");

    fireEvent.click(within(panel).getByRole("button", { name: "Open session" }));
    expect(panel).not.toHaveAttribute("data-maximized");
    expect(toolbar).not.toHaveClass("traffic-light-clearance");
  });

  it("keeps a running space through a failed poll, and gives way once it is gone", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, retryDelay: 0 } },
    });
    renderWithSpaces(<SpaceNewSessionPanel active />, {
      path: "/?space_start=1",
      queryClient,
    });
    expect(await screen.findByText("shows Board")).toBeInTheDocument();
    // The opening screen is up while the space's frame is still on its way.
    beginSpaceOpening("1", "Board");

    vi.mocked(getSpace).mockRejectedValue(new ApiError("Service unavailable", 503, null));
    await act(async () => {
      await queryClient.refetchQueries();
      // The query notifies its observers after a tick.
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 20);
      });
    });
    expect(queryClient.getQueryState(spaceKey("1"))?.status).toBe("error");
    expect(screen.getByText("shows Board")).toBeInTheDocument();
    // A transient failure keeps the opening screen where it is.
    expect(useSpaceRailRequest.getState().opening).not.toBeNull();

    vi.mocked(getSpace).mockRejectedValue(new ApiError("Not found", 404, null));
    await act(async () => {
      await queryClient.refetchQueries();
    });
    await waitFor(() => expect(screen.queryByText("shows Board")).toBeNull());
    expect(useSpaceRailRequest.getState().opening).toBeNull();
  });

  it("gives way to an opening screen when the session never shows the space", async () => {
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    // The session leaves its panel on another tab each time, so the space is never shown.
    beginSpaceOpening(BOARD.id, "Board");
    renderWithSpaces(<Rail conversationId="conv_1" onShow={() => false} />, {
      path: `/c/conv_1?space=${BOARD.id}`,
    });
    await waitFor(() => expect(useSpaceRailRequest.getState().opening).toBeNull());
  });

  it("opens full screen when space code asks, and shows nothing without a space", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    useSpaceRailRequest.setState({ newSessionMaximized: true });
    renderWithSpaces(<SpaceNewSessionPanel active />, { path: "/?space_start=1" });
    expect(await screen.findByRole("complementary", { name: "Board" })).toHaveAttribute(
      "data-maximized",
      "true",
    );
  });

  it("stays away from other pages and from sessions", () => {
    const { unmount } = renderWithSpaces(<SpaceNewSessionPanel active />, { path: "/" });
    expect(screen.queryByTestId("space-new-session-panel")).toBeNull();
    unmount();
    renderWithSpaces(<SpaceNewSessionPanel active={false} />, { path: "/?space_start=1" });
    expect(screen.queryByTestId("space-new-session-panel")).toBeNull();
    expect(getSpace).not.toHaveBeenCalled();
  });

  it.each([
    ["on", SPACES_INFO],
    ["off", { ...SPACES_INFO, features: {}, space_sharing: false }],
  ])("renders nothing for a malformed session URL with spaces %s", (_state, info) => {
    for (const path of ["/c/%E0%A4", "/c/100%"]) {
      const { unmount } = renderWithSpaces(<SpaceNewSessionPanel active={false} />, {
        path,
        info,
      });
      expect(screen.queryByTestId("space-new-session-panel")).toBeNull();
      unmount();
    }
  });

  it("names the space in the URL in full screen, and closes back to a plain New session", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    renderWithSpaces(<SpaceNewSessionPanel active />, { path: "/?space_start=1" });
    const panel = await screen.findByRole("complementary", { name: "Board" });

    fireEvent.click(within(panel).getByRole("button", { name: "Full screen" }));
    expect(screen.getByLabelText("location")).toHaveTextContent("/?space_start=1&space=1");
    fireEvent.click(within(panel).getByRole("button", { name: "Open session" }));
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/\?space_start=1$/);

    fireEvent.click(within(panel).getByRole("button", { name: "Close Board" }));
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/$/);
    expect(screen.queryByTestId("space-new-session-panel")).toBeNull();
  });

  it("keeps a full screen space full screen for a request before its session exists", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(getSpaceSession).mockResolvedValue(null);
    const { openSpaceSession: openSession } = await vi.importActual<typeof SpaceSessionModule>(
      "@/spaces/host/spaceSession",
    );
    let navigate: ((url: string) => void) | null = null;
    function CaptureNavigate() {
      const go = useNavigate();
      useEffect(() => {
        navigate = (url: string) => go(url);
      }, [go]);
      return null;
    }
    renderWithSpaces(
      <>
        <SpaceNewSessionPanel active />
        <CaptureNavigate />
      </>,
      { path: "/?space_start=1&space=1" },
    );
    const panel = await screen.findByRole("complementary", { name: "Board" });
    await waitFor(() => expect(panel).toHaveAttribute("data-maximized", "true"));

    // A click in the full screen space before its session exists: New session's composer gets
    // the request, the space stays full screen, and the Create session menu opens beside it.
    await act(async () => {
      await openSession(BOARD, "Space action\n{}", navigate!, { deliver: true, actionId: "a1" });
    });

    expect(panel).toHaveAttribute("data-maximized", "true");
    const search = new URLSearchParams(
      screen.getByLabelText("location").textContent!.replace(/^[^?]*/, ""),
    );
    expect(search.get("prompt")).toContain("Space action");
    expect(search.get("space_start")).toBe("1");
    expect(search.get("space")).toBe("1");
    expect(await screen.findByRole("dialog", { name: "Create session" })).toBeInTheDocument();
  });

  describe("creating its session from the full screen space", () => {
    let navigate: ((url: string, replace?: boolean) => void) | null = null;
    function CaptureNavigate() {
      const go = useNavigate();
      useEffect(() => {
        navigate = (url: string, replace = false) => go(url, { replace });
      }, [go]);
      return null;
    }

    async function renderFullScreen() {
      vi.mocked(getSpace).mockResolvedValue(BOARD);
      // AppShell's New session panel: shown while no session is open.
      function Shell() {
        const location = useLocation();
        return <SpaceNewSessionPanel active={!location.pathname.startsWith("/c/")} sidebarOpen />;
      }
      renderWithSpaces(
        <>
          <Shell />
          <CaptureNavigate />
        </>,
        { path: "/?space_start=1" },
      );
      const panel = await screen.findByRole("complementary", { name: "Board" });
      fireEvent.click(within(panel).getByRole("button", { name: "Full screen" }));
      const space = within(panel).getByText("shows Board");
      // Create session: New session moves to the session at its temporary ID, then its real one.
      act(() => navigate!("/c/temp:abc?space_start=1"));
      return { panel, space };
    }

    it("keeps the same space full screen over the session until the session shows it", async () => {
      const { panel, space } = await renderFullScreen();

      // Not the session view: the same panel, and the same space in it, still fill the screen.
      expect(screen.getByRole("complementary", { name: "Board" })).toBe(panel);
      expect(panel).toHaveAttribute("data-maximized", "true");
      expect(panel).toHaveAttribute("aria-busy", "true");
      expect(panel).toHaveAttribute("inert");
      expect(within(panel).getByText("shows Board")).toBe(space);
      expect(within(panel).getByTestId("session-state-badge")).toHaveAttribute(
        "data-state",
        "starting",
      );
      act(() => navigate!("/c/conv_9", true));
      expect(within(panel).getByText("shows Board")).toBe(space);
      // On the session's own page before it links the space: neither the URL nor the full
      // screen state names it, yet its replies are hidden, so they stay unread.
      expect(spaceCoversConversation(useSpaceRailRequest.getState(), "conv_9", null)).toBe(true);

      // The session shows the space full screen, but its frame isn't connected yet.
      act(() => setFullScreenSpace("1"));
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 300);
      });
      expect(screen.getByRole("complementary", { name: "Board" })).toBe(panel);

      act(() => noteSpaceFrameConnected("1"));
      await waitFor(() => expect(screen.queryByTestId("space-new-session-panel")).toBeNull());
      expect(useSpaceRailRequest.getState().handoffCover).toBeNull();
    });

    it("shows the session when it couldn't take the space", async () => {
      await renderFullScreen();
      act(() => navigate!("/c/conv_9", true));

      act(() => noteSpaceStartFailed("1"));

      await waitFor(() => expect(screen.queryByTestId("space-new-session-panel")).toBeNull());
    });

    it("stops covering when the viewer goes elsewhere", async () => {
      await renderFullScreen();
      act(() => navigate!("/c/conv_9", true));
      expect(screen.getByTestId("space-new-session-panel")).toBeInTheDocument();

      act(() => navigate!("/c/conv_other"));

      expect(screen.queryByTestId("space-new-session-panel")).toBeNull();
    });

    it("keeps the space's panel over the session it creates, whose pages carry no navigation state", async () => {
      vi.mocked(getSpace).mockResolvedValue(BOARD);
      function Shell() {
        const location = useLocation();
        return <SpaceNewSessionPanel active={!location.pathname.startsWith("/c/")} sidebarOpen />;
      }
      renderWithSpaces(
        <>
          <Shell />
          <CaptureNavigate />
        </>,
        { path: "/?space_start=1&space=1" },
      );
      const panel = await screen.findByRole("complementary", { name: "Board" });
      await waitFor(() => expect(panel).toHaveAttribute("data-maximized", "true"));

      // Create session: the session's pages carry no navigation state.
      act(() => navigate!("/c/temp:abc?space_start=1"));
      act(() => navigate!("/c/conv_9", true));

      expect(screen.getByTestId("space-new-session-panel")).toBeInTheDocument();
    });

    it("doesn't cover a session opened another way", async () => {
      vi.mocked(getSpace).mockResolvedValue(BOARD);
      useSpaceRailRequest.setState({ newSessionMaximized: true });
      function Shell() {
        const location = useLocation();
        return <SpaceNewSessionPanel active={!location.pathname.startsWith("/c/")} />;
      }
      renderWithSpaces(
        <>
          <Shell />
          <CaptureNavigate />
        </>,
        { path: "/?space_start=1&space=1" },
      );
      await screen.findByRole("complementary", { name: "Board" });

      act(() => navigate!("/c/conv_existing"));

      expect(screen.queryByTestId("space-new-session-panel")).toBeNull();
    });
  });

  it("shows a message the full screen space wrote in its Create session menu", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    useSpaceRailRequest.setState({ newSessionMaximized: true });
    renderWithSpaces(<SpaceNewSessionPanel active />, {
      path: "/?space_start=1&space=1&prompt=Rewrite%20every%20card",
    });
    const panel = await screen.findByRole("complementary", { name: "Board" });
    await waitFor(() => expect(panel).toHaveAttribute("data-maximized", "true"));

    act(() =>
      requestSpaceCreateSessionMenu({
        prompt: "Rewrite every card",
        spaceId: "1",
        spaceName: "Board",
      }),
    );

    const review = await screen.findByTestId("space-open-session-review");
    expect(review).toHaveTextContent("Written by the space “Board”");
    expect(review).toHaveTextContent("Rewrite every card");
  });

  it("enters and leaves full screen from the right sidebar, remembering the space's mode", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    renderWithSpaces(<SpaceNewSessionPanel active sidebarOpen />, { path: "/?space_start=1" });
    const panel = await screen.findByRole("complementary", { name: "Board" });
    fireEvent.click(within(panel).getByRole("button", { name: "Full screen" }));
    expect(panel).toHaveAttribute("data-maximized", "true");
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("1")).toBe(true);
    fireEvent.click(within(panel).getByRole("button", { name: "Open session" }));
    expect(panel).not.toHaveAttribute("data-maximized");
    expect(useSpaceRailRequest.getState().fullScreenBySpace.get("1")).toBe(false);
  });

  it("fills the screen for a fresh-tab space URL without changing the sidebar", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    renderWithSpaces(<SpaceNewSessionPanel active sidebarOpen />, {
      path: "/?space_start=1&space=1",
    });
    const panel = await screen.findByRole("complementary", { name: "Board" });
    await waitFor(() => expect(panel).toHaveAttribute("data-maximized", "true"));

    fireEvent.click(within(panel).getByRole("button", { name: "Open session" }));
    expect(panel).not.toHaveAttribute("data-maximized");
  });
});
