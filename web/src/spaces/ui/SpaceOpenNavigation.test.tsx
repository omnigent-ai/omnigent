import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { Route, Routes, useLocation as useRouterLocation } from "react-router-dom";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";

import { useIsSideBySideSidebarViewport } from "@/hooks/useIsSideBySideSidebarViewport";
import { Link, reactRouterRouting, RoutingProvider, useLocation } from "@/lib/routing";
import {
  noteSpaceFrameConnected,
  resetSpaceRailRequests,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import * as spaceApi from "@/spaces/api/spaceApi";
import { SpaceOpeningScreen } from "./SpaceOpeningScreen";
import { SpaceOpenPage } from "./SpaceOpenPage";
import { SpaceSidebarNav } from "./SpaceSidebarNav";
import {
  resetSpaceNavigationTrackerForTests,
  useSpaceNavigate,
  useSpaceNavigationTracker,
} from "./spaceNavigation";
import { renderWithSpaces, spaceFixture } from "./testUtils";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof spaceApi>()),
  getSpace: vi.fn(),
  getSpaceContent: vi.fn(),
  getSpaceShelf: vi.fn(),
  getSpaceSession: vi.fn(),
}));

const hostRouting = {
  ...reactRouterRouting,
  useLocation: () => ({ ...useRouterLocation(), key: "default", state: null }),
};

// Like the app root, record the committed pathname before the page's effects run.
function AppRoot({ children }: { children: ReactNode }) {
  const { pathname } = useLocation();
  useSpaceNavigationTracker(pathname);
  return <div>{children}</div>;
}

function SpaceCodeOpen() {
  const open = useSpaceNavigate();
  return (
    <button type="button" onClick={() => open("/space/board")}>
      Open from space
    </button>
  );
}

function Sidebar() {
  const sideBySide = useIsSideBySideSidebarViewport();
  return (
    <nav aria-label="Sidebar" data-side-by-side={String(sideBySide)}>
      <SpaceSidebarNav active={false} />
    </nav>
  );
}

function App({ host = true }: { host?: boolean }) {
  return (
    <RoutingProvider value={host ? hostRouting : reactRouterRouting}>
      <AppRoot>
        <Sidebar />
        <SpaceOpeningScreen />
        <Link to="?view=updated">Change query</Link>
        <Routes>
          <Route path="/space/:spaceId" element={<SpaceOpenPage />} />
          <Route
            path="*"
            element={
              <>
                <Link to="/space/board">Open link</Link>
                <SpaceCodeOpen />
              </>
            }
          />
        </Routes>
      </AppRoot>
    </RoutingProvider>
  );
}

function setup({ narrow = false, host = true, path = "/c/another" } = {}) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: narrow && query.includes("max-width: 1180.98px"),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  vi.mocked(spaceApi.getSpaceShelf).mockResolvedValue({
    pinned: [{ id: "board", name: "Board" }],
    hasOwned: true,
  });
  vi.mocked(spaceApi.getSpace).mockResolvedValue(spaceFixture({ id: "board", name: "Board" }));
  vi.mocked(spaceApi.getSpaceContent).mockImplementation(() => new Promise(() => {}));
  vi.mocked(spaceApi.getSpaceSession).mockImplementation(() => new Promise(() => {}));
  return renderWithSpaces(<App host={host} />, { path });
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
  resetSpaceNavigationTrackerForTests();
  resetSpaceRailRequests();
});

function recordOpenings() {
  const openings: string[] = [];
  onTestFinished(
    useSpaceRailRequest.subscribe((state) => {
      if (state.opening) openings.push(state.opening.spaceId);
    }),
  );
  return openings;
}

it("keeps the opening screen off an in-app side-by-side sidebar click", async () => {
  setup({ narrow: true });
  const openings = recordOpenings();
  expect(screen.getByRole("navigation", { name: "Sidebar" })).toHaveAttribute(
    "data-side-by-side",
    "true",
  );
  fireEvent.click(await screen.findByRole("link", { name: "Board" }));
  await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/space/board"));
  await waitFor(() => expect(spaceApi.getSpace).toHaveBeenCalled());
  expect(screen.getByRole("navigation", { name: "Sidebar" })).toBeVisible();
  expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  expect(openings).toEqual([]);
});

it("keeps the opening screen off a desktop open failure's in-app fallback", async () => {
  setup();
  const openings = recordOpenings();
  vi.mocked(spaceApi.getSpace).mockRejectedValueOnce(new Error("Temporary error"));
  fireEvent.click(await screen.findByRole("link", { name: "Board" }));
  await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/space/board"));
  await waitFor(() => expect(spaceApi.getSpace).toHaveBeenCalledTimes(2));
  expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  expect(openings).toEqual([]);
});

it.each([true, false])(
  "shows the opening screen on a fresh space link (host: %s)",
  async (host) => {
    setup({ path: "/space/board", host });
    await waitFor(() =>
      expect(screen.getByTestId("space-opening-screen")).toHaveTextContent("Opening Board"),
    );
    // Updating only the query does not turn the document's first page into an in-app open.
    fireEvent.click(screen.getByRole("link", { name: "Change query" }));
    expect(screen.getByTestId("space-opening-screen")).toBeVisible();
    act(() => noteSpaceFrameConnected("board"));
    expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  },
);

it("still recognizes an in-app open with the standard router", async () => {
  setup({ host: false });
  fireEvent.click(screen.getByRole("link", { name: "Open link" }));
  await waitFor(() => expect(spaceApi.getSpace).toHaveBeenCalled());
  expect(screen.queryByTestId("space-opening-screen")).toBeNull();
});

it("recognizes space code navigation even if the host drops location state", async () => {
  setup();
  fireEvent.click(screen.getByRole("button", { name: "Open from space" }));
  await waitFor(() => expect(spaceApi.getSpace).toHaveBeenCalled());
  expect(screen.queryByTestId("space-opening-screen")).toBeNull();
});
