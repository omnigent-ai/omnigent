import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { Link, Route, Routes, useLocation } from "react-router-dom";
import { useMemo } from "react";
import type { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";

import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  SpaceApiError,
  getSpace,
  getSpaceContent,
  getSpaceSession,
  getSpaceShelf,
  linkSpaceToSession,
} from "@/spaces/api/spaceApi";
import { openSpaceFullScreen } from "@/spaces/host/spaceSession";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import {
  rememberSpaceFullScreen,
  resetSpaceRailRequests,
  spaceOpensFullScreen,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { SpaceOpenPage } from "./SpaceOpenPage";
import { sessionSpacesKey, spaceKey } from "./spaceQueries";
import { renderWithSpaces, spaceFixture } from "./testUtils";
import type * as SpaceSessionModule from "@/spaces/host/spaceSession";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: vi.fn(() => false),
}));

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSpace: vi.fn(),
  getSpaceContent: vi.fn(() => neverAnswers()),
  getSpaceShelf: vi.fn(),
  getSpaceSession: vi.fn(),
  linkSpaceToSession: vi.fn(),
}));
vi.mock("@/spaces/host/spaceSession", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceSessionModule>()),
  openSpaceFullScreen: vi.fn(),
}));

const BOARD = spaceFixture({ id: "board" });

/** A request that never answers, so the content stays in flight for the test. */
function neverAnswers(): Promise<never> {
  return new Promise<never>(() => {
    // Pending for the whole test.
  });
}

/** Shows the link state the session's page got. */
function StateProbe() {
  const { state } = useLocation();
  return (
    <span aria-label="keep sidebar">
      {String((state as { keepSidebar?: boolean } | null)?.keepSidebar)}
    </span>
  );
}

afterEach(() => {
  vi.clearAllMocks();
  vi.mocked(useIsMobileViewport).mockReturnValue(false);
  resetSpaceRailRequests();
});

describe("a space's link", () => {
  it("starts loading the space's content before the session opens", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    let contentRequestedAtOpen = false;
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, go) => {
      contentRequestedAtOpen = vi.mocked(getSpaceContent).mock.calls.length > 0;
      go("/c/conv_7");
    });
    renderWithSpaces(<SpaceOpenPage />, { path: "/space/board", route: "/space/:spaceId" });

    await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7"));
    expect(contentRequestedAtOpen).toBe(true);
    expect(getSpaceContent).toHaveBeenCalledWith("board", expect.anything());
  });

  it.each([
    ["with no remembered mode", undefined],
    ["even when last viewed docked", false],
  ])(
    "opens the space full screen in the viewer's space session on a fresh tab (%s)",
    async (_label, remembered) => {
      if (remembered !== undefined) rememberSpaceFullScreen("board", remembered);
      vi.mocked(getSpace).mockResolvedValue(BOARD);
      vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, navigate) =>
        navigate("/c/conv_7"),
      );
      renderWithSpaces(<SpaceOpenPage />, { path: "/space/board", route: "/space/:spaceId" });

      // The session's URL names the space filling the screen, so Forward opens it the same way.
      await waitFor(() =>
        expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7?space=board"),
      );
      expect(openSpaceFullScreen).toHaveBeenCalledWith(BOARD, expect.any(Function), {
        keepSidebar: false,
        fullScreen: true,
      });
    },
  );

  it("ignores remembered desktop docked mode when opening a space on a phone", async () => {
    rememberSpaceFullScreen("board", false);
    vi.mocked(useIsMobileViewport).mockReturnValue(true);
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, navigate) =>
      navigate("/?space_start=board"),
    );
    renderWithSpaces(<SpaceOpenPage />, {
      path: { pathname: "/space/board", state: { keepSidebar: true } },
      route: "/space/:spaceId",
    });

    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(
        "/?space_start=board&space=board",
      ),
    );
    expect(openSpaceFullScreen).toHaveBeenCalledWith(BOARD, expect.any(Function), {
      keepSidebar: true,
      fullScreen: true,
    });
    // Opening on a phone does not overwrite the desktop docked preference.
    expect(spaceOpensFullScreen("board")).toBe(false);
  });

  it("restores the space's remembered docked mode when opened from inside Omnigent", async () => {
    rememberSpaceFullScreen("board", false);
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, navigate) =>
      navigate("/c/conv_7"),
    );
    renderWithSpaces(<SpaceOpenPage />, {
      path: { pathname: "/space/board", state: { keepSidebar: true } },
      route: "/space/:spaceId",
    });

    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(/^\/c\/conv_7$/),
    );
    expect(openSpaceFullScreen).toHaveBeenCalledWith(BOARD, expect.any(Function), {
      keepSidebar: true,
      fullScreen: false,
    });
  });

  // The sessions the sidebar has loaded, read as the page mounts.
  let loadedSessions: string[] = [];
  function PageInSidebar() {
    const sidebar = useMemo(
      () => ({ loadedRows: loadedSessions.map((id) => ({ id })) }) as never,
      [],
    );
    return (
      <SidebarDataContext.Provider value={sidebar}>
        <SpaceOpenPage />
      </SidebarDataContext.Provider>
    );
  }

  /**
   * Opens the space from its link once, with the real session helpers over a stand-in server,
   * and leaves a link back to it on the session's page.
   */
  async function openOnce() {
    const real = await vi.importActual<typeof SpaceSessionModule>("@/spaces/host/spaceSession");
    onTestFinished(() => real.forgetSpaceSessionStarts());
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(getSpaceSession).mockResolvedValue("conv_7");
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD]);
    vi.mocked(openSpaceFullScreen).mockImplementation(real.openSpaceFullScreen);
    loadedSessions = ["conv_7"];
    const view = renderWithSpaces(
      <Routes>
        <Route path="/space/:spaceId" element={<PageInSidebar />} />
        <Route
          path="*"
          element={
            <Link to="/space/board" state={{ keepSidebar: true }}>
              Board
            </Link>
          }
        />
      </Routes>,
      { path: { pathname: "/space/board", state: { keepSidebar: true } } },
    );
    await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7"));
    expect(linkSpaceToSession).toHaveBeenCalledTimes(1);
    return view;
  }

  it("goes at once to the session it last opened the space beside, asking the server afterwards", async () => {
    await openOnce();
    let answerLookup: (sessionId: string) => void = () => {};
    vi.mocked(getSpaceSession).mockReturnValue(
      new Promise((resolve) => {
        answerLookup = resolve;
      }),
    );

    fireEvent.click(screen.getByRole("link", { name: "Board" }));

    // The server is being asked, and the page is already on the session, nothing linked yet.
    await waitFor(() => expect(getSpaceSession).toHaveBeenCalledTimes(2));
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7?space=board");
    expect(openSpaceFullScreen).toHaveBeenCalledTimes(1);
    expect(linkSpaceToSession).toHaveBeenCalledTimes(1);

    // Still the space's session: the usual link follows.
    await act(async () => answerLookup("conv_7"));
    await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalledTimes(2));
    expect(linkSpaceToSession).toHaveBeenLastCalledWith("board", "conv_7", true, {});
  });

  it.each<[string, (queryClient: QueryClient) => void]>([
    [
      "the sidebar no longer lists that session",
      () => {
        loadedSessions = [];
      },
    ],
    [
      "that session no longer shows the space",
      (queryClient) => queryClient.setQueryData(sessionSpacesKey("conv_7"), []),
    ],
    [
      "that session's spaces are not loaded",
      (queryClient) => queryClient.removeQueries({ queryKey: sessionSpacesKey("conv_7") }),
    ],
  ])("waits for the space's session, as on a first open, when %s", async (_label, change) => {
    const { queryClient } = await openOnce();
    change(queryClient);
    let answerLookup: (sessionId: string) => void = () => {};
    vi.mocked(getSpaceSession).mockReturnValue(
      new Promise((resolve) => {
        answerLookup = resolve;
      }),
    );

    fireEvent.click(screen.getByRole("link", { name: "Board" }));

    // The page stays on the space's link until the server says which session is the space's.
    await waitFor(() => expect(getSpaceSession).toHaveBeenCalledTimes(2));
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/space\/board$/);
    expect(screen.getByText("Opening space…")).toBeVisible();

    await act(async () => answerLookup("conv_7"));
    await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7"));
    expect(linkSpaceToSession).toHaveBeenCalledTimes(2);
  });

  it("opens New session, asking for no session, once the viewer can no longer edit the space", async () => {
    const { queryClient } = await openOnce();
    const viewer = { ...BOARD, permissions: { ...BOARD.permissions, publish: false } };
    vi.mocked(getSpace).mockResolvedValue(viewer);
    queryClient.setQueryData(spaceKey("board"), viewer);

    fireEvent.click(screen.getByRole("link", { name: "Board" }));

    // A viewer who can't edit has no space session: the session known from before is not used.
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("space_start=board"),
    );
    expect(getSpaceSession).toHaveBeenCalledTimes(1);
    expect(linkSpaceToSession).toHaveBeenCalledTimes(1);
  });

  it("leaves the sidebar as it was when opened from inside Omnigent", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    let navigate: ((url: string) => void) | undefined;
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, go) => {
      navigate = go;
    });
    renderWithSpaces(
      <Routes>
        <Route path="/" element={<Link to="/space/board">Board</Link>} />
        <Route path="/space/:spaceId" element={<SpaceOpenPage />} />
        <Route path="*" element={<StateProbe />} />
      </Routes>,
    );

    fireEvent.click(screen.getByRole("link", { name: "Board" }));
    await waitFor(() =>
      expect(openSpaceFullScreen).toHaveBeenCalledWith(BOARD, expect.any(Function), {
        keepSidebar: true,
        fullScreen: true,
      }),
    );
    // The session's page is a new entry, so it carries the decision on.
    act(() => navigate!("/c/conv_7"));
    expect(screen.getByLabelText("keep sidebar")).toHaveTextContent("true");
    // A space opened from inside Omnigent shows no opening screen.
    expect(useSpaceRailRequest.getState().opening).toBeNull();
  });

  it("tells the session's page to close the sidebar for a link opened fresh", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, go) => go("/c/conv_7"));
    renderWithSpaces(
      <Routes>
        <Route path="/space/:spaceId" element={<SpaceOpenPage />} />
        <Route path="*" element={<StateProbe />} />
      </Routes>,
      { path: "/space/board" },
    );

    expect(await screen.findByLabelText("keep sidebar")).toHaveTextContent("false");
    // A link opened fresh shows the opening screen, with the space's name, until the space is on
    // screen beside the session.
    expect(useSpaceRailRequest.getState().opening).toMatchObject({
      spaceId: "board",
      name: "Launch board",
    });
  });

  it("keeps the sidebar open for a pinned row", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockResolvedValue(undefined);
    renderWithSpaces(<SpaceOpenPage />, {
      path: { pathname: "/space/board", state: { keepSidebar: true } },
      route: "/space/:spaceId",
    });
    await waitFor(() =>
      expect(openSpaceFullScreen).toHaveBeenCalledWith(BOARD, expect.any(Function), {
        keepSidebar: true,
        fullScreen: true,
      }),
    );
  });

  it("explains a space it can't open, with a way back", async () => {
    vi.mocked(getSpace).mockRejectedValue(new Error("This space was deleted."));
    renderWithSpaces(<SpaceOpenPage />, { path: "/space/gone", route: "/space/:spaceId" });

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn’t open the space");
    expect(alert).toHaveTextContent("This space was deleted.");
    fireEvent.click(screen.getByRole("link", { name: "Back to your spaces" }));
    expect(screen.getByLabelText("location")).toHaveTextContent("/space");
    expect(openSpaceFullScreen).not.toHaveBeenCalled();
  });

  it("offers Retry when opening it fails, and begins the opening screen again on Retry", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen)
      .mockRejectedValueOnce(new Error("Network error"))
      .mockImplementationOnce(async (_space, go) => {
        // Retry opens the space again, so the opening screen covers the session it moves to.
        expect(useSpaceRailRequest.getState().opening).toMatchObject({ spaceId: "board" });
        go("/c/conv_7");
      });
    renderWithSpaces(<SpaceOpenPage />, { path: "/space/board", route: "/space/:spaceId" });

    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(openSpaceFullScreen).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7"));
  });

  it("says a deleted or unshared space isn't available, without retrying, and offers Unpin", async () => {
    vi.mocked(getSpace).mockRejectedValue(
      new SpaceApiError({ status: 404, code: "NOT_FOUND", message: "Space not found" }),
    );
    vi.mocked(getSpaceShelf).mockResolvedValue({
      pinned: [{ id: "gone", name: "Old board" }],
      hasOwned: true,
    });
    renderWithSpaces(<SpaceOpenPage />, { path: "/space/gone", route: "/space/:spaceId" });

    expect(await screen.findByText("“Old board” isn’t available")).toBeInTheDocument();
    expect(
      screen.getByText(/It was deleted, or you no longer have access to it/),
    ).toBeInTheDocument();
    expect(getSpace).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.getByRole("button", { name: "Unpin from sidebar" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to your spaces" })).toBeInTheDocument();
  });
});
