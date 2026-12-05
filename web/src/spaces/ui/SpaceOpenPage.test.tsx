import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { Link, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { type OmnigentAnalyticsEvent, setOmnigentHostConfig } from "@/lib/host";
import { SpaceApiError, getSpace, getSpaceShelf } from "@/spaces/api/spaceApi";
import { openSpaceFullScreen } from "@/spaces/host/spaceSession";
import { SpaceOpenPage } from "./SpaceOpenPage";
import { renderWithSpaces, spaceFixture } from "./testUtils";
import type * as SpaceSessionModule from "@/spaces/host/spaceSession";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSpace: vi.fn(),
  getSpaceShelf: vi.fn(),
}));
vi.mock("@/spaces/host/spaceSession", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceSessionModule>()),
  openSpaceFullScreen: vi.fn(),
}));

const BOARD = spaceFixture({ id: "board" });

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
  setOmnigentHostConfig({});
});

describe("a space's link", () => {
  it("starts timing the open before the space's metadata loads", () => {
    const events: OmnigentAnalyticsEvent[] = [];
    setOmnigentHostConfig({ analytics: (event) => events.push(event) });
    // The metadata never arrives: the open is timed from the page, not from the metadata.
    vi.mocked(getSpace).mockReturnValue(new Promise(() => {}));

    renderWithSpaces(<SpaceOpenPage />, { path: "/space/board", route: "/space/:spaceId" });

    expect(events).toContainEqual(
      expect.objectContaining({
        type: "interaction_phase",
        interactionKind: "open_space",
        phase: "start",
        name: "link",
      }),
    );
  });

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
    });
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

  it("times the retried open of a space as a new open", async () => {
    const events: OmnigentAnalyticsEvent[] = [];
    setOmnigentHostConfig({ analytics: (event) => events.push(event) });
    vi.mocked(getSpace).mockResolvedValue(BOARD);
    vi.mocked(openSpaceFullScreen)
      .mockRejectedValueOnce(new Error("Network error"))
      .mockResolvedValueOnce(undefined);
    renderWithSpaces(<SpaceOpenPage />, { path: "/space/board", route: "/space/:spaceId" });
    const opens = () =>
      events.filter(
        (event) =>
          event.type === "interaction_phase" &&
          event.interactionKind === "open_space" &&
          event.phase === "start",
      ).length;
    await waitFor(() => expect(opens()).toBe(1));

    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));

    await waitFor(() => expect(opens()).toBe(2));
    setOmnigentHostConfig({});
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
