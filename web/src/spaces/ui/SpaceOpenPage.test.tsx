import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { Link, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { QueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import {
  SpaceApiError,
  getSpace,
  getSpaceContent,
  getSpaceShelf,
  linkSpaceToSession,
} from "@/spaces/api/spaceApi";
import { openSpaceFullScreen } from "@/spaces/host/spaceSession";
import { SpaceOpenPage } from "./SpaceOpenPage";
import { sessionSpacesKey } from "./spaceQueries";
import { renderWithSpaces, spaceFixture } from "./testUtils";
import type * as SpaceSessionModule from "@/spaces/host/spaceSession";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSpace: vi.fn(),
  getSpaceContent: vi.fn(() => neverAnswers()),
  getSpaceShelf: vi.fn(),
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

afterEach(() => vi.clearAllMocks());

describe("a space's link", () => {
  it("opens the space full screen in the viewer's space session", async () => {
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
      listedIn: expect.any(Function),
      linkWhileOpening: expect.any(Function),
    });
  });

  it("links a listed session in the background and caches what the link answers", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(linkSpaceToSession).mockResolvedValue([BOARD]);
    const queryClient = new QueryClient();
    let linkWhileOpening: ((sessionId: string) => Promise<unknown>) | undefined;
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, _go, options) => {
      linkWhileOpening = options?.linkWhileOpening;
    });
    renderWithSpaces(<SpaceOpenPage />, {
      path: "/space/board",
      route: "/space/:spaceId",
      queryClient,
    });

    await waitFor(() => expect(linkWhileOpening).toBeDefined());
    await linkWhileOpening!("conv_listed");
    expect(linkSpaceToSession).toHaveBeenCalledWith("board", "conv_listed", true, {
      handlesActions: true,
    });
    expect(queryClient.getQueryData(sessionSpacesKey("conv_listed"))).toEqual([BOARD]);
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

  it("says when a background link fails after the page has moved on, and reads the shelf again", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(linkSpaceToSession).mockRejectedValueOnce(new Error("network down"));
    const errorToast = vi.spyOn(toast, "error").mockImplementation(() => "");
    const queryClient = new QueryClient();
    queryClient.setQueryData(sessionSpacesKey("conv_listed"), [BOARD]);
    let linkWhileOpening: ((sessionId: string) => Promise<unknown>) | undefined;
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, _go, options) => {
      linkWhileOpening = options?.linkWhileOpening;
    });
    const view = renderWithSpaces(<SpaceOpenPage />, {
      path: "/space/board",
      route: "/space/:spaceId",
      queryClient,
    });
    await waitFor(() => expect(linkWhileOpening).toBeDefined());

    view.unmount();
    await expect(linkWhileOpening!("conv_listed")).resolves.toBeUndefined();

    expect(errorToast).toHaveBeenCalledTimes(1);
    expect(queryClient.getQueryState(sessionSpacesKey("conv_listed"))?.isInvalidated).toBe(true);
    errorToast.mockRestore();
  });

  it("knows a session already lists the space only from that session's cached panel list", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    const queryClient = new QueryClient();
    queryClient.setQueryData(sessionSpacesKey("conv_listed"), [BOARD]);
    queryClient.setQueryData(sessionSpacesKey("conv_other"), [spaceFixture({ id: "other" })]);
    let listedIn: ((sessionId: string) => boolean) | undefined;
    vi.mocked(openSpaceFullScreen).mockImplementation(async (_space, _go, options) => {
      listedIn = options?.listedIn;
    });
    renderWithSpaces(<SpaceOpenPage />, {
      path: "/space/board",
      route: "/space/:spaceId",
      queryClient,
    });

    await waitFor(() => expect(listedIn).toBeDefined());
    expect(listedIn!("conv_listed")).toBe(true);
    expect(listedIn!("conv_other")).toBe(false);
    expect(listedIn!("conv_not_cached")).toBe(false);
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
        listedIn: expect.any(Function),
        linkWhileOpening: expect.any(Function),
      }),
    );
    // The session's page is a new entry, so it carries the decision on.
    act(() => navigate!("/c/conv_7"));
    expect(screen.getByLabelText("keep sidebar")).toHaveTextContent("true");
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
        listedIn: expect.any(Function),
        linkWhileOpening: expect.any(Function),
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

  it("offers Retry when opening it fails", async () => {
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen)
      .mockRejectedValueOnce(new Error("Network error"))
      .mockResolvedValueOnce(undefined);
    renderWithSpaces(<SpaceOpenPage />, { path: "/space/board", route: "/space/:spaceId" });

    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(openSpaceFullScreen).toHaveBeenCalledTimes(2));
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
