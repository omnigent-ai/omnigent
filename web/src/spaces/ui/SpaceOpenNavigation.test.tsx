// Guards how a space link page tells an in-app open from a fresh link when a host router
// discards navigation state and keys, so the opening screen never covers the sidebar.
import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { Route, Routes, useLocation as useRouterLocation } from "react-router-dom";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";

import { Link, reactRouterRouting, RoutingProvider, useLocation } from "@/lib/routing";
import {
  noteSpaceFrameConnected,
  resetSpaceRailRequests,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import type * as IdentityModule from "@/lib/identity";
import { forgetSpaceSessionStarts } from "@/spaces/host/spaceSession";
import { SpaceOpeningScreen } from "./SpaceOpeningScreen";
import { SpaceOpenPage } from "./SpaceOpenPage";
import { SpaceSidebarNav } from "./SpaceSidebarNav";
import { resetSpaceNavigationTrackerForTests, useSpaceNavigationTracker } from "./spaceNavigation";
import { renderWithSpaces, spaceFixture } from "./testUtils";

const transport = vi.hoisted(() => ({
  fetch: vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>(),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (input: RequestInfo | URL, init?: RequestInit) =>
    transport.fetch(input, init),
}));

function answer(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

const hostRouting = {
  ...reactRouterRouting,
  useLocation: () => ({ ...useRouterLocation(), key: "default", state: null }),
};

// Like the app root, record the committed pathname before the page's effects run.
function AppRoot({ children }: { children: ReactNode }) {
  const { pathname, search } = useLocation();
  useSpaceNavigationTracker(pathname, search);
  return <div>{children}</div>;
}

function Sidebar() {
  return (
    <nav aria-label="Sidebar">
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
          <Route path="/c/:sessionId" element={<div>Session page</div>} />
          <Route path="*" element={null} />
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
  const board = spaceFixture({ id: "board", name: "Board" });
  let answerSession!: (sessionId: string) => void;
  const session = new Promise<string>((resolve) => {
    answerSession = resolve;
  });
  transport.fetch.mockImplementation(async (input, init) => {
    const method = init?.method ?? "GET";
    const pathname = String(input).split("?")[0];
    if (method === "GET" && pathname === "/v1/spaces/shelf") {
      return answer({ pinned: [{ id: "board", name: "Board" }], has_owned: true });
    }
    if (method === "GET" && pathname === "/v1/spaces/board") return answer(board);
    if (method === "GET" && pathname === "/v1/spaces/board/content") {
      return answer({
        revision_id: "rev-1",
        html: "<main></main>",
        sdk_version: 1,
        capabilities: [],
      });
    }
    if (method === "GET" && pathname === "/v1/spaces/board/session") {
      return answer({ session_id: await session });
    }
    if (method === "PUT" && pathname === "/v1/spaces/board/sessions/conv_1") {
      return answer({ items: [board] });
    }
    throw new Error(`Unexpected ${method} ${pathname}`);
  });
  const view = renderWithSpaces(<App host={host} />, { path });
  return { ...view, answerSession };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  transport.fetch.mockReset();
  forgetSpaceSessionStarts();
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

it("switches to the pinned space and shows its loading view before its session answers", async () => {
  const { answerSession } = setup({ host: false });
  const pin = await screen.findByRole("link", { name: "Board" });
  fireEvent.click(pin);
  expect(screen.getByLabelText("location")).toHaveTextContent(/^\/space\/board$/);
  expect(pin).toHaveAttribute("aria-current", "page");
  expect(screen.getByText("Opening space…")).toBeVisible();
  expect(screen.queryByText("Session page")).toBeNull();
  expect(pin).not.toHaveAttribute("aria-busy");
  await act(async () => answerSession("conv_1"));
  await waitFor(() =>
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=board"),
  );
});

it("starts no opening screen when a narrow-window pin click opens its space page", async () => {
  const { answerSession } = setup({ narrow: true });
  const openings = recordOpenings();
  fireEvent.click(await screen.findByRole("link", { name: "Board" }));
  await waitFor(() => expect(screen.getByLabelText("location")).toHaveTextContent("/space/board"));
  await waitFor(() =>
    expect(transport.fetch).toHaveBeenCalledWith("/v1/spaces/board", expect.anything()),
  );
  expect(screen.getByRole("navigation", { name: "Sidebar" })).toBeVisible();
  expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  await act(async () => answerSession("conv_1"));
  await waitFor(() =>
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=board"),
  );
  expect(screen.getByText("Session page")).toBeVisible();
  expect(screen.getByRole("navigation", { name: "Sidebar" })).toBeVisible();
  expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  expect(openings).toEqual([]);
});

it.each([true, false])(
  "shows the opening screen on a fresh space link (host: %s)",
  async (host) => {
    const { answerSession } = setup({ path: "/space/board", host });
    await waitFor(() =>
      expect(screen.getByTestId("space-opening-screen")).toHaveTextContent("Opening Board"),
    );
    // Updating only the query does not turn the document's first page into an in-app open.
    fireEvent.click(screen.getByRole("link", { name: "Change query" }));
    expect(screen.getByTestId("space-opening-screen")).toBeVisible();
    await act(async () => answerSession("conv_1"));
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_1?space=board"),
    );
    expect(screen.getByText("Session page")).toBeVisible();
    expect(screen.getByTestId("space-opening-screen")).toBeVisible();
    act(() => noteSpaceFrameConnected("board"));
    expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  },
);
