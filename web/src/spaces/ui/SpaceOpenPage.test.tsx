import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { Route, Routes, useLocation as useRouterLocation } from "react-router-dom";
import { useMemo } from "react";
import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";

import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { SpaceApiError, getSpace, getSpaceContent, getSpaceShelf } from "@/spaces/api/spaceApi";
import { openSpaceFullScreen } from "@/spaces/host/spaceSession";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import {
  basenamedRouting,
  Link,
  reactRouterRouting,
  RoutingProvider,
  useLocation,
  useNavigate,
} from "@/lib/routing";
import {
  rememberSpaceFullScreen,
  resetSpaceRailRequests,
  spaceOpensFullScreen,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { SpaceOpenPage } from "./SpaceOpenPage";
import * as spaceNavigation from "./spaceNavigation";
import { resetSpaceNavigationTrackerForTests, useSpaceNavigationTracker } from "./spaceNavigation";
import { sessionSpacesKey, spaceKey } from "./spaceQueries";
import { renderWithSpaces, spaceFixture } from "./testUtils";
import type * as SpaceSessionModule from "@/spaces/host/spaceSession";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";
import type * as IdentityModule from "@/lib/identity";

vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: vi.fn(() => false),
}));

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSpace: vi.fn(),
  getSpaceContent: vi.fn(() => neverAnswers()),
  getSpaceShelf: vi.fn(),
}));
// The requests the session helpers send: which session is the space's, and the link to it.
const transport = vi.hoisted(() => ({
  fetch: vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>(),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (input: RequestInfo | URL, init?: RequestInit) =>
    transport.fetch(input, init),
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

/** Shows the opening screen's state, so a test can see whether the page is in-app. */
function InAppProbe() {
  const { state } = useLocation();
  return <span aria-label="in app">{String((state as { inApp?: boolean } | null)?.inApp)}</span>;
}

afterEach(() => {
  vi.clearAllMocks();
  vi.mocked(useIsMobileViewport).mockReturnValue(false);
  resetSpaceRailRequests();
  resetSpaceNavigationTrackerForTests();
});

describe("a space's link", () => {
  it("starts only one real open in StrictMode with cached details", async () => {
    const real = await vi.importActual<typeof SpaceSessionModule>("@/spaces/host/spaceSession");
    onTestFinished(() => {
      real.forgetSpaceSessionStarts();
      transport.fetch.mockReset();
    });
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockImplementation(real.openSpaceFullScreen);
    serve(() => Promise.resolve(answer(CONV_7_IS_ITS_SESSION)));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(spaceKey("board"), BOARD);
    renderWithSpaces(<SpaceOpenPage />, {
      path: "/space/board",
      route: "/space/:spaceId",
      queryClient,
      strictMode: true,
    });
    await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7"));
    expect(openSpaceFullScreen).toHaveBeenCalledTimes(1);
    expect(lookups()).toHaveLength(1);
    expect(links()).toHaveLength(1);
  });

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

  it("titles the tab with the space's name while it opens", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockImplementation(() => neverAnswers());
    renderWithSpaces(<SpaceOpenPage />, { path: "/space/board", route: "/space/:spaceId" });

    await waitFor(() => expect(document.title).toBe("Launch board · Spaces"));
  });

  it("opens the space full screen on a fresh tab when nothing is remembered", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, navigate) =>
      navigate("/c/conv_7"),
    );
    renderWithSpaces(<SpaceOpenPage />, { path: "/space/board", route: "/space/:spaceId" });

    // The session's URL names the space filling the screen, so Forward opens it the same way.
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7?space=board"),
    );
    expect(openSpaceFullScreen).toHaveBeenCalledWith(
      BOARD,
      expect.any(Function),
      expect.objectContaining({ fullScreen: true }),
    );
  });

  it("opens the space docked on a fresh tab when the viewer last viewed it docked, leaving the memory as it is", async () => {
    rememberSpaceFullScreen("board", false);
    const real = await vi.importActual<typeof SpaceSessionModule>("@/spaces/host/spaceSession");
    onTestFinished(() => {
      real.forgetSpaceSessionStarts();
      transport.fetch.mockReset();
    });
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockImplementation(real.openSpaceFullScreen);
    serve(() => Promise.resolve(answer(CONV_7_IS_ITS_SESSION)));

    renderWithSpaces(<SpaceOpenPage />, { path: "/space/board", route: "/space/:spaceId" });

    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(/^\/c\/conv_7$/),
    );
    // The session's panel is asked to show the space docked, and the link carries no full screen.
    expect(useSpaceRailRequest.getState().requested).toEqual({
      conversationId: "conv_7",
      key: "space:board",
      maximize: false,
    });
    expect(links()).toHaveLength(1);
    expect(spaceOpensFullScreen("board")).toBe(false);
  });

  it("ignores remembered desktop docked mode when opening a space on a phone", async () => {
    rememberSpaceFullScreen("board", false);
    vi.mocked(useIsMobileViewport).mockReturnValue(true);
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, navigate) =>
      navigate("/?space_start=board"),
    );
    renderWithSpaces(<SpaceOpenPage />, {
      path: { pathname: "/space/board", state: { inApp: true } },
      route: "/space/:spaceId",
    });

    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(
        "/?space_start=board&space=board",
      ),
    );
    expect(openSpaceFullScreen).toHaveBeenCalledWith(
      BOARD,
      expect.any(Function),
      expect.objectContaining({ fullScreen: true }),
    );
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
      path: { pathname: "/space/board", state: { inApp: true } },
      route: "/space/:spaceId",
    });

    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(/^\/c\/conv_7$/),
    );
    expect(openSpaceFullScreen).toHaveBeenCalledWith(
      BOARD,
      expect.any(Function),
      expect.objectContaining({ fullScreen: false }),
    );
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

  const answer = (body: unknown) =>
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  const CONV_7_IS_ITS_SESSION = { session_id: "conv_7", version: "v" };
  /**
   * The stand-in server: `lookup` says which session is the space's; a link to `linkable` answers
   * at once.
   */
  function serve(lookup: () => Promise<Response>, linkable = "conv_7") {
    transport.fetch.mockImplementation((input, init) => {
      const method = init?.method ?? "GET";
      const url = String(input);
      if (method === "GET" && /\/spaces\/board\/session(\?|$)/.test(url)) return lookup();
      if (method === "PUT" && url.includes(`/spaces/board/sessions/${linkable}`)) {
        return Promise.resolve(answer({ items: [] }));
      }
      return Promise.reject(new Error(`unexpected ${method} ${url}`));
    });
  }
  const sent = (method: string, path: RegExp) =>
    transport.fetch.mock.calls.filter(
      ([input, init]) => (init?.method ?? "GET") === method && path.test(String(input)),
    );
  const lookups = () => sent("GET", /\/spaces\/board\/session(\?|$)/);
  const links = () => sent("PUT", /\/spaces\/board\/sessions\/conv_7/);

  it("retries failed details and session links with the real opener", async () => {
    const real = await vi.importActual<typeof SpaceSessionModule>("@/spaces/host/spaceSession");
    onTestFinished(() => {
      real.forgetSpaceSessionStarts();
      transport.fetch.mockReset();
    });
    vi.mocked(getSpace).mockRejectedValue(new Error("Space details failed"));
    vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: [], hasOwned: true });
    vi.mocked(openSpaceFullScreen).mockImplementation(real.openSpaceFullScreen);
    transport.fetch.mockImplementation((input, init) => {
      const method = init?.method ?? "GET";
      if (method === "GET" && /\/spaces\/board\/session(\?|$)/.test(String(input))) {
        return Promise.resolve(answer(CONV_7_IS_ITS_SESSION));
      }
      return Promise.reject(new Error("Session link failed"));
    });
    renderWithSpaces(<SpaceOpenPage />, { path: "/space/board", route: "/space/:spaceId" });

    expect(await screen.findByRole("alert")).toHaveTextContent("Space details failed");
    expect(openSpaceFullScreen).not.toHaveBeenCalled();
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Session link failed"));
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/space\/board$/);
    serve(() => Promise.resolve(answer(CONV_7_IS_ITS_SESSION)));
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(useSpaceRailRequest.getState().opening).toMatchObject({ spaceId: "board" });
    await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7"));
    expect(links()).toHaveLength(2);
  });

  /**
   * Opens the space from its link once, with the real session helpers over a stand-in server,
   * and leaves a link back to it on the session's page.
   */
  const stableHostRouting = basenamedRouting("/embed", {
    ...reactRouterRouting,
    useLocation: () => ({ ...useRouterLocation(), key: "default" }),
  });

  function NavigationTracker() {
    const { pathname, search } = useLocation();
    useSpaceNavigationTracker(pathname, search);
    return null;
  }

  function NavigationControls() {
    const navigate = useNavigate();
    return (
      <>
        <Link to="/c/elsewhere">Elsewhere</Link>
        <Link to="?space=board">Show fullscreen</Link>
        <Link to="?panel=files">Show docked</Link>
        <Link to="?space=other">Another space</Link>
        <button type="button" onClick={() => navigate(-1)}>
          Back
        </button>
        <button type="button" onClick={() => navigate(1)}>
          Forward
        </button>
        <button type="button" onClick={() => navigate("/c/elsewhere")}>
          Navigate elsewhere
        </button>
      </>
    );
  }

  async function openOnce({ host = false, inApp = true } = {}) {
    const real = await vi.importActual<typeof SpaceSessionModule>("@/spaces/host/spaceSession");
    onTestFinished(() => {
      real.forgetSpaceSessionStarts();
      transport.fetch.mockReset();
    });
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockImplementation(real.openSpaceFullScreen);
    serve(() => Promise.resolve(answer(CONV_7_IS_ITS_SESSION)));
    loadedSessions = ["conv_7"];
    const prefix = host ? "/embed" : "";
    const view = renderWithSpaces(
      <RoutingProvider value={host ? stableHostRouting : reactRouterRouting}>
        <NavigationTracker />
        <NavigationControls />
        <Routes>
          <Route path={`${prefix}/space/:spaceId`} element={<PageInSidebar />} />
          <Route
            path="*"
            element={
              <Link to="/space/board" state={{ inApp }}>
                Board
              </Link>
            }
          />
        </Routes>
      </RoutingProvider>,
      { path: { pathname: `${prefix}/space/board`, state: { inApp } } },
    );
    await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7"));
    expect(links()).toHaveLength(1);
    // The session's side panel has the space among those it shows.
    view.queryClient.setQueryData(sessionSpacesKey("conv_7"), [BOARD]);
    return view;
  }

  it("goes at once to the session it last opened the space beside, asking the server afterwards", async () => {
    await openOnce();
    let answerLookup: () => void = () => {};
    serve(
      () =>
        new Promise((resolve) => {
          answerLookup = () => resolve(answer(CONV_7_IS_ITS_SESSION));
        }),
    );

    fireEvent.click(screen.getByRole("link", { name: "Board" }));

    // The server is being asked, and the page is already on the session, nothing linked yet.
    await waitFor(() => expect(lookups()).toHaveLength(2));
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7?space=board");
    expect(openSpaceFullScreen).toHaveBeenCalledTimes(1);
    expect(links()).toHaveLength(1);
    await act(async () => answerLookup());
  });

  it.each([
    ["in-app", false, true, "conv_8"],
    ["direct link in an embedded host", true, false, "conv_8"],
    ["the server confirms the same session", false, true, "conv_7"],
  ])(
    "never corrects an abandoned remembered session after Back (%s)",
    async (_label, host, inApp, sessionId) => {
      await openOnce({ host, inApp });
      let answerLookup: () => void = () => {};
      serve(
        () =>
          new Promise((resolve) => {
            answerLookup = () => resolve(answer({ session_id: sessionId, version: "v" }));
          }),
        sessionId,
      );
      fireEvent.click(screen.getByRole("link", { name: "Board" }));
      await waitFor(() => expect(lookups()).toHaveLength(2));
      const location = screen.getByLabelText("location");
      expect(location).toHaveTextContent("/c/conv_7?space=board");
      fireEvent.click(screen.getByRole("link", { name: "Elsewhere" }));
      expect(location).toHaveTextContent("/c/elsewhere");
      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      expect(location).toHaveTextContent("/c/conv_7?space=board");
      await act(async () => answerLookup());
      await act(async () => {});
      expect(location).toHaveTextContent("/c/conv_7?space=board");
      expect(sent("PUT", /\/spaces\/board\/sessions\/conv_8/)).toHaveLength(0);
      expect(links()).toHaveLength(1);
    },
  );

  it("ends an open after Back and Forward leave and return to its session", async () => {
    await openOnce();
    fireEvent.click(screen.getByRole("link", { name: "Elsewhere" }));
    let answerLookup: () => void = () => {};
    serve(
      () =>
        new Promise((resolve) => {
          answerLookup = () => resolve(answer({ session_id: "conv_8", version: "v" }));
        }),
      "conv_8",
    );
    fireEvent.click(screen.getByRole("link", { name: "Board" }));
    await waitFor(() => expect(lookups()).toHaveLength(2));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/elsewhere");
    fireEvent.click(screen.getByRole("button", { name: "Forward" }));
    await act(async () => answerLookup());
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7?space=board");
    expect(sent("PUT", /\/spaces\/board\/sessions\/conv_8/)).toHaveLength(0);
  });

  it("allows fullscreen and docked query changes without abandoning the open", async () => {
    await openOnce({ host: true });
    let answerLookup: () => void = () => {};
    serve(
      () =>
        new Promise((resolve) => {
          answerLookup = () => resolve(answer({ session_id: "conv_8", version: "v" }));
        }),
      "conv_8",
    );
    fireEvent.click(screen.getByRole("link", { name: "Board" }));
    await waitFor(() => expect(lookups()).toHaveLength(2));
    fireEvent.click(screen.getByRole("link", { name: "Show docked" }));
    fireEvent.click(screen.getByRole("link", { name: "Show fullscreen" }));
    await act(async () => answerLookup());
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("/embed/c/conv_8?space=board"),
    );
    expect(sent("PUT", /\/spaces\/board\/sessions\/conv_8/)).toHaveLength(1);
  });

  it("permanently abandons an open after another fullscreen space is shown", async () => {
    await openOnce();
    let answerLookup: () => void = () => {};
    serve(
      () =>
        new Promise((resolve) => {
          answerLookup = () => resolve(answer({ session_id: "conv_8", version: "v" }));
        }),
      "conv_8",
    );
    fireEvent.click(screen.getByRole("link", { name: "Board" }));
    await waitFor(() => expect(lookups()).toHaveLength(2));
    fireEvent.click(screen.getByRole("link", { name: "Another space" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    await act(async () => answerLookup());
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7?space=board");
    expect(sent("PUT", /\/spaces\/board\/sessions\/conv_8/)).toHaveLength(0);
  });

  it("does not navigate after leaving and returning while a correction is linking", async () => {
    await openOnce();
    let answerLink: () => void = () => {};
    transport.fetch.mockImplementation((input, init) => {
      const method = init?.method ?? "GET";
      const url = String(input);
      if (method === "GET" && /\/spaces\/board\/session(\?|$)/.test(url)) {
        return Promise.resolve(answer({ session_id: "conv_8", version: "v" }));
      }
      if (method === "PUT" && url.includes("/spaces/board/sessions/conv_8")) {
        return new Promise((resolve) => {
          answerLink = () => resolve(answer({ items: [] }));
        });
      }
      return Promise.reject(new Error(`unexpected ${method} ${url}`));
    });
    fireEvent.click(screen.getByRole("link", { name: "Board" }));
    await waitFor(() => expect(sent("PUT", /\/spaces\/board\/sessions\/conv_8/)).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Navigate elsewhere" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    await act(async () => answerLink());
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7?space=board");
  });

  it("removes its navigation listener after the remembered-session check settles", async () => {
    const subscribe = spaceNavigation.onSpaceNavigation;
    const active = new Set<() => void>();
    const spy = vi.spyOn(spaceNavigation, "onSpaceNavigation").mockImplementation((listener) => {
      const unsubscribe = subscribe(listener);
      active.add(unsubscribe);
      return () => {
        unsubscribe();
        active.delete(unsubscribe);
      };
    });
    onTestFinished(() => spy.mockRestore());
    await openOnce();
    await waitFor(() => expect(active.size).toBe(0));
    let answerLookup: () => void = () => {};
    serve(
      () =>
        new Promise((resolve) => {
          answerLookup = () => resolve(answer(CONV_7_IS_ITS_SESSION));
        }),
    );
    fireEvent.click(screen.getByRole("link", { name: "Board" }));
    await waitFor(() => expect(lookups()).toHaveLength(2));
    expect(active.size).toBe(1);
    await act(async () => answerLookup());
    await waitFor(() => expect(active.size).toBe(0));
  });

  it("moves the viewer on when the session it went to at once is no longer the space's", async () => {
    await openOnce();
    serve(() => Promise.resolve(answer({ session_id: "conv_8", version: "v" })), "conv_8");

    fireEvent.click(screen.getByRole("link", { name: "Board" }));

    // The page went to the session it knew, then to the space's current one, which is linked.
    await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_8"));
    expect(sent("PUT", /\/spaces\/board\/sessions\/conv_8/)).toHaveLength(1);
    expect(links()).toHaveLength(1);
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
    let answerLookup: () => void = () => {};
    serve(
      () =>
        new Promise((resolve) => {
          answerLookup = () => resolve(answer(CONV_7_IS_ITS_SESSION));
        }),
    );

    fireEvent.click(screen.getByRole("link", { name: "Board" }));

    // The page stays on the space's link until the server says which session is the space's.
    await waitFor(() => expect(lookups()).toHaveLength(2));
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/space\/board$/);
    expect(screen.getByText("Opening space…")).toBeVisible();

    await act(async () => answerLookup());
    await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_7"));
    expect(links()).toHaveLength(2);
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
    expect(lookups()).toHaveLength(1);
    expect(links()).toHaveLength(1);
  });

  it("opens a space from inside Omnigent without an opening screen", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    let navigate: ((url: string) => void) | undefined;
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, go) => {
      navigate = go;
    });
    renderWithSpaces(
      <Routes>
        <Route path="/" element={<Link to="/space/board">Board</Link>} />
        <Route path="/space/:spaceId" element={<SpaceOpenPage />} />
        <Route path="*" element={<InAppProbe />} />
      </Routes>,
    );

    fireEvent.click(screen.getByRole("link", { name: "Board" }));
    await waitFor(() =>
      expect(openSpaceFullScreen).toHaveBeenCalledWith(
        BOARD,
        expect.any(Function),
        expect.objectContaining({ fullScreen: true }),
      ),
    );
    act(() => navigate!("/c/conv_7"));
    expect(useSpaceRailRequest.getState().opening).toBeNull();
  });

  it("shows the opening screen for a link opened fresh, with the space's name", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, go) => go("/c/conv_7"));
    renderWithSpaces(
      <Routes>
        <Route path="/space/:spaceId" element={<SpaceOpenPage />} />
        <Route path="*" element={<InAppProbe />} />
      </Routes>,
      { path: "/space/board" },
    );

    expect(await screen.findByLabelText("in app")).toHaveTextContent("undefined");
    // A link opened fresh shows the opening screen, with the space's name, until the space is on
    // screen beside the session.
    expect(useSpaceRailRequest.getState().opening).toMatchObject({
      spaceId: "board",
      name: "Launch board",
    });
  });

  it("opens a pinned row in the mode the viewer last chose", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen).mockResolvedValue(undefined);
    renderWithSpaces(<SpaceOpenPage />, {
      path: { pathname: "/space/board", state: { inApp: true } },
      route: "/space/:spaceId",
    });
    await waitFor(() =>
      expect(openSpaceFullScreen).toHaveBeenCalledWith(
        BOARD,
        expect.any(Function),
        expect.objectContaining({ fullScreen: true }),
      ),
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
