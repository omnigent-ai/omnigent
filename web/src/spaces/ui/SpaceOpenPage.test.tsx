import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { Link, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  type Space,
  SpaceApiError,
  getSpace,
  getSpaceContent,
  getSpaceShelf,
} from "@/spaces/api/spaceApi";
import {
  knownSpaceSession,
  openSpaceAtKnownSession,
  openSpaceFullScreen,
} from "@/spaces/host/spaceSession";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import {
  rememberSpaceFullScreen,
  resetSpaceRailRequests,
  spaceOpensFullScreen,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { SpaceOpenPage } from "./SpaceOpenPage";
import { sessionSpacesKey } from "./spaceQueries";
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
}));
vi.mock("@/spaces/host/spaceSession", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceSessionModule>()),
  openSpaceFullScreen: vi.fn(),
  knownSpaceSession: vi.fn(() => null),
  openSpaceAtKnownSession: vi.fn(),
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
  vi.mocked(knownSpaceSession).mockReturnValue(null);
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

  function PageInSidebar({ sidebar }: { sidebar: never }) {
    return (
      <SidebarDataContext.Provider value={sidebar}>
        <SpaceOpenPage />
      </SidebarDataContext.Provider>
    );
  }

  /** The page with the sessions the sidebar has loaded, and the spaces a session shows. */
  function openWithSidebar(loadedSessionIds: string[], shownBeside: Record<string, Space[]>) {
    const view = renderWithSpaces(
      <PageInSidebar sidebar={{ loadedRows: loadedSessionIds.map((id) => ({ id })) } as never} />,
      {
        path: { pathname: "/space/board", state: { keepSidebar: true } },
        route: "/space/:spaceId",
      },
    );
    for (const [sessionId, spaces] of Object.entries(shownBeside)) {
      view.queryClient.setQueryData(sessionSpacesKey(sessionId), spaces);
    }
    return view;
  }

  it("goes at once to the session it last opened the space beside, asking the server afterwards", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(knownSpaceSession).mockReturnValue("conv_7");
    vi.mocked(openSpaceAtKnownSession).mockImplementation((_space, sessionId, navigate) =>
      navigate(`/c/${sessionId}`),
    );
    openWithSidebar(["conv_7"], { conv_7: [BOARD] });

    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7?space=board"),
    );
    expect(openSpaceAtKnownSession).toHaveBeenCalledWith(BOARD, "conv_7", expect.any(Function), {
      keepSidebar: true,
      fullScreen: true,
    });
    // No lookup before the page moves.
    expect(openSpaceFullScreen).not.toHaveBeenCalled();
  });

  it.each([
    ["the sidebar no longer lists that session", [], { conv_7: [BOARD] }, BOARD],
    ["that session no longer shows the space", ["conv_7"], { conv_7: [] }, BOARD],
    ["that session's spaces were never loaded", ["conv_7"], {}, BOARD],
    [
      "the viewer can no longer edit the space",
      ["conv_7"],
      { conv_7: [BOARD] },
      { ...BOARD, permissions: { ...BOARD.permissions, publish: false } },
    ],
  ])(
    "looks the space's session up, as on a first open, when %s",
    async (_label, loaded, shownBeside, space) => {
      vi.mocked(getSpace).mockResolvedValue(space);
      vi.mocked(knownSpaceSession).mockReturnValue("conv_7");
      vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, navigate) =>
        navigate("/c/conv_9"),
      );
      openWithSidebar(loaded, shownBeside);

      await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_9"));
      expect(openSpaceAtKnownSession).not.toHaveBeenCalled();
    },
  );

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
