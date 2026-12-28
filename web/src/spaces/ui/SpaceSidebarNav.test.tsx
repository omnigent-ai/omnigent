import type { QueryClient } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useMemo } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Conversation } from "@/hooks/useConversations";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import {
  markConversationRead,
  markConversationUnread,
  resetReadStateForTests,
  seedRunUnreadBaseline,
} from "@/hooks/useUnseenConversations";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { Link, useNavigate } from "@/lib/routing";
import { Route, Routes } from "react-router-dom";
import { setMutedProjects } from "@/lib/sessionMute";
import {
  noteSpaceHandoffCover,
  resetSpaceRailRequests,
  setFullScreenSpace,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import {
  getSpace,
  getSpaceSession,
  getSpaceShelf,
  linkSpaceToSession,
} from "@/spaces/api/spaceApi";
import { openSpaceInSession, spaceRailKey } from "@/spaces/host/spaceSession";
import { PINNED_SPACES_COLLAPSED_STORAGE_KEY, SpaceSidebarNav } from "./SpaceSidebarNav";
import {
  SPACE_SHELF_KEY,
  sessionSpacesKey,
  spaceSessionKey,
  useShowSpaceInSession,
} from "./spaceQueries";
import { SpaceOpenPage } from "./SpaceOpenPage";
import { renderWithSpaces, SPACES_INFO, spaceFixture } from "./testUtils";
import { useChatStore } from "@/store/chatStore";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSpace: vi.fn(),
  getSpaceShelf: vi.fn(),
  getSpaceSession: vi.fn(),
  linkSpaceToSession: vi.fn(),
}));

beforeEach(() => {
  vi.mocked(getSpaceSession).mockResolvedValue(null);
});
afterEach(() => {
  localStorage.removeItem(PINNED_SPACES_COLLAPSED_STORAGE_KEY);
  vi.clearAllMocks();
  resetSpaceRailRequests();
  resetReadStateForTests();
});

/** Goes back one entry, as the browser's Back does. */
function BackButton() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(-1)}>
      Back
    </button>
  );
}

describe("Space in the sidebar", () => {
  it("lists the viewer's pinned spaces under Space, each opening beside its session from where it is", async () => {
    vi.mocked(getSpaceShelf).mockResolvedValue({
      pinned: [
        { id: "board", name: "Launch board" },
        { id: "kpi", name: "KPI story" },
      ],
      hasOwned: true,
    });
    vi.mocked(getSpace).mockResolvedValue(spaceFixture({ id: "kpi", name: "KPI story" }));
    let answer: (sessionId: string) => void = () => {};
    vi.mocked(getSpaceSession).mockImplementation(async (spaceId) =>
      spaceId === "kpi"
        ? new Promise<string>((resolve) => {
            answer = resolve;
          })
        : null,
    );
    vi.mocked(linkSpaceToSession).mockResolvedValue([]);
    const onNavigate = vi.fn();
    renderWithSpaces(<SpaceSidebarNav active={false} onNavigate={onNavigate} />, {
      path: "/c/another",
    });

    expect(screen.getByRole("link", { name: "Spaces" })).toHaveAttribute("href", "/space");
    const pinned = await screen.findByRole("list", { name: "Pinned spaces" });
    const kpi = within(pinned).getByRole("link", { name: "KPI story" });
    // A link still, for a new tab.
    expect(kpi).toHaveAttribute("href", "/space/kpi");
    fireEvent.click(kpi);
    expect(onNavigate).toHaveBeenCalled();
    const location = screen.getByLabelText("location");
    // The page stays while the space's session is looked up; the row shows the wait.
    await waitFor(() => expect(getSpaceSession).toHaveBeenCalledWith("kpi"));
    expect(location).toHaveTextContent(/^\/c\/another$/);
    expect(kpi).toHaveAttribute("aria-busy", "true");
    expect(
      within(kpi.closest("li") as HTMLElement).getByTestId("pinned-space-opening"),
    ).toBeVisible();

    // Then its session opens, the space full screen there by default.
    act(() => answer("session-kpi"));
    await waitFor(() => expect(location).toHaveTextContent("/c/session-kpi?space=kpi"));
    expect(linkSpaceToSession).toHaveBeenCalledWith("kpi", "session-kpi", true, {});
    await waitFor(() => expect(kpi).not.toHaveAttribute("aria-busy"));
    expect(screen.queryByTestId("pinned-space-opening")).toBeNull();
  });

  it("leaves a pinned space's link to a click for a new tab", async () => {
    vi.mocked(getSpaceShelf).mockResolvedValue({
      pinned: [{ id: "kpi", name: "KPI story" }],
      hasOwned: true,
    });
    renderWithSpaces(<SpaceSidebarNav active={false} />, { path: "/c/another" });
    const pinned = await screen.findByRole("list", { name: "Pinned spaces" });
    const kpi = within(pinned).getByRole("link", { name: "KPI story" });
    // The browser keeps the click: nothing prevents it, and the link still names the space.
    expect(fireEvent.click(kpi, { metaKey: true })).toBe(true);
    expect(kpi).toHaveAttribute("href", "/space/kpi");
    expect(getSpace).not.toHaveBeenCalled();
    expect(getSpaceSession).not.toHaveBeenCalledWith("kpi");
  });

  describe("opens that overlap or are left behind", () => {
    const answers = new Map<string, (sessionId: string) => void>();
    // The rows read their spaces' sessions as they mount; only lookups after that are the opens'.
    let opening = false;
    beforeEach(() => {
      answers.clear();
      opening = false;
      vi.mocked(getSpaceShelf).mockResolvedValue({
        pinned: [
          { id: "board", name: "Launch board" },
          { id: "kpi", name: "KPI story" },
        ],
        hasOwned: true,
      });
      vi.mocked(getSpace).mockImplementation(async (spaceId) => spaceFixture({ id: spaceId }));
      vi.mocked(getSpaceSession).mockImplementation(async (spaceId) =>
        opening
          ? new Promise<string>((resolve) => {
              answers.set(spaceId, resolve);
            })
          : null,
      );
      vi.mocked(linkSpaceToSession).mockResolvedValue([]);
    });
    const clickPin = async (name: string) => {
      const pinned = await screen.findByRole("list", { name: "Pinned spaces" });
      // The rows' own reads come first.
      await waitFor(() =>
        expect(vi.mocked(getSpaceSession).mock.calls.length).toBeGreaterThanOrEqual(2),
      );
      opening = true;
      fireEvent.click(within(pinned).getByRole("link", { name }));
    };

    it.each([
      ["the first", ["board", "kpi"]],
      ["the last", ["kpi", "board"]],
    ])("opens only the last space chosen when %s one's session answers first", async (_, order) => {
      renderWithSpaces(<SpaceSidebarNav active={false} />, { path: "/c/another" });
      await clickPin("Launch board");
      await clickPin("KPI story");
      await waitFor(() => expect(answers.size).toBe(2));
      const [first, second] = order;
      await act(async () => answers.get(first)?.(`session-${first}`));
      await act(async () => answers.get(second)?.(`session-${second}`));
      const location = screen.getByLabelText("location");
      await waitFor(() => expect(location).toHaveTextContent("/c/session-kpi?space=kpi"));
      // The first choice opens nothing, even after the second has.
      await act(async () => {});
      expect(location).toHaveTextContent("/c/session-kpi?space=kpi");
      expect(linkSpaceToSession).toHaveBeenCalledWith("kpi", "session-kpi", true, {});
    });

    it("leaves the newer space showing beside a session both open beside", async () => {
      renderWithSpaces(<SpaceSidebarNav active={false} />, { path: "/c/another" });
      await clickPin("Launch board");
      await clickPin("KPI story");
      await waitFor(() => expect(answers.size).toBe(2));
      await act(async () => answers.get("kpi")?.("session-shared"));
      const location = screen.getByLabelText("location");
      await waitFor(() => expect(location).toHaveTextContent("/c/session-shared?space=kpi"));

      // The older space's answer names the same session: it links nothing and picks no tab there.
      await act(async () => answers.get("board")?.("session-shared"));
      expect(linkSpaceToSession).not.toHaveBeenCalledWith("board", expect.anything(), true, {});
      expect(useSpaceRailRequest.getState().requested?.key).toBe(spaceRailKey("kpi"));
      expect(location).toHaveTextContent("/c/session-shared?space=kpi");
    });

    it("doesn't start an open whose space answers after a newer one", async () => {
      let answerBoard: (space: ReturnType<typeof spaceFixture>) => void = () => {};
      vi.mocked(getSpace).mockImplementation(async (spaceId) =>
        spaceId === "board"
          ? new Promise((resolve) => {
              answerBoard = resolve;
            })
          : spaceFixture({ id: spaceId }),
      );
      renderWithSpaces(<SpaceSidebarNav active={false} />, { path: "/c/another" });
      await clickPin("Launch board");
      await clickPin("KPI story");
      await waitFor(() => expect(answers.has("kpi")).toBe(true));
      await act(async () => answers.get("kpi")?.("session-kpi"));
      const location = screen.getByLabelText("location");
      await waitFor(() => expect(location).toHaveTextContent("/c/session-kpi?space=kpi"));

      await act(async () => answerBoard(spaceFixture({ id: "board" })));
      // The older open neither asks for its session nor picks its tab beside one.
      expect(answers.has("board")).toBe(false);
      expect(useSpaceRailRequest.getState().requested?.key).toBe(spaceRailKey("kpi"));
      expect(location).toHaveTextContent("/c/session-kpi?space=kpi");
    });

    it("opens a pinned space clicked while another space's link page is still opening", async () => {
      // The link page's space details wait too, so the pin is clicked before its open starts.
      let answerBoardDetails: (space: ReturnType<typeof spaceFixture>) => void = () => {};
      vi.mocked(getSpace).mockImplementation(async (spaceId) =>
        spaceId === "board"
          ? new Promise((resolve) => {
              answerBoardDetails = resolve;
            })
          : spaceFixture({ id: spaceId }),
      );
      const boardLookups: ((sessionId: string) => void)[] = [];
      let clicked = false;
      vi.mocked(getSpaceSession).mockImplementation(async (spaceId) => {
        if (spaceId === "board") {
          return new Promise<string>((resolve) => {
            boardLookups.push(resolve);
          });
        }
        if (!clicked) return null;
        return new Promise<string>((resolve) => {
          answers.set(spaceId, resolve);
        });
      });
      renderWithSpaces(
        <>
          <SpaceSidebarNav active={false} />
          <Routes>
            <Route path="/space/:spaceId" element={<SpaceOpenPage />} />
          </Routes>
        </>,
        { path: { pathname: "/space/board", state: { inApp: true } } },
      );
      await waitFor(() => expect(getSpace).toHaveBeenCalledWith("board", expect.anything()));
      const pinned = await screen.findByRole("list", { name: "Pinned spaces" });
      clicked = true;
      fireEvent.click(within(pinned).getByRole("link", { name: "KPI story" }));
      await waitFor(() => expect(answers.has("kpi")).toBe(true));
      // Then the link page's details come, and it asks for its space's session.
      const rowReads = boardLookups.length;
      await act(async () => answerBoardDetails(spaceFixture({ id: "board" })));
      await waitFor(() => expect(boardLookups.length).toBeGreaterThan(rowReads));

      // The link page's answer comes first: it gives way to the newer choice.
      await act(async () => boardLookups.forEach((resolve) => resolve("session-board")));
      const location = screen.getByLabelText("location");
      expect(location).toHaveTextContent(/^\/space\/board$/);
      expect(linkSpaceToSession).not.toHaveBeenCalledWith("board", expect.anything(), true, {});

      await act(async () => answers.get("kpi")?.("session-kpi"));
      await waitFor(() => expect(location).toHaveTextContent("/c/session-kpi?space=kpi"));
      expect(useSpaceRailRequest.getState().requested?.key).toBe(spaceRailKey("kpi"));
    });

    it("shows Retry on the space's own page when a pin can't be opened beside a link page that gave way", async () => {
      // The link page for the board waits on its details, and gives way to the pin.
      let answerBoardDetails: (space: ReturnType<typeof spaceFixture>) => void = () => {};
      vi.mocked(getSpace).mockImplementation(async (spaceId) =>
        spaceId === "board"
          ? new Promise((resolve) => {
              answerBoardDetails = resolve;
            })
          : spaceFixture({ id: spaceId, name: "KPI story" }),
      );
      vi.mocked(linkSpaceToSession).mockRejectedValue(new Error("link refused"));
      renderWithSpaces(
        <>
          <SpaceSidebarNav active={false} />
          <Routes>
            <Route path="/space/:spaceId" element={<SpaceOpenPage />} />
          </Routes>
        </>,
        { path: { pathname: "/space/board", state: { inApp: true } } },
      );
      await waitFor(() => expect(getSpace).toHaveBeenCalledWith("board", expect.anything()));
      await clickPin("KPI story");
      await waitFor(() => expect(answers.has("kpi")).toBe(true));
      const firstLookup = answers.get("kpi");
      // Its session is found, but showing the space there fails: the pin falls back to the
      // space's own page, which the link page's component shows without having given way.
      await act(async () => firstLookup?.("session-kpi"));
      const location = screen.getByLabelText("location");
      await waitFor(() => expect(location).toHaveTextContent(/^\/space\/kpi$/));
      await waitFor(() => expect(answers.get("kpi")).not.toBe(firstLookup));
      await act(async () => answers.get("kpi")?.("session-kpi"));
      expect(await screen.findByRole("button", { name: "Retry" })).toBeVisible();
      answerBoardDetails(spaceFixture({ id: "board" }));
    });

    it.each([
      ["stays there", false, /^\/c\/elsewhere$/],
      ["comes Back", true, /^\/c\/another$/],
    ])(
      "leaves a viewer who went elsewhere during the lookup and %s where they are",
      async (_, goBack, stays) => {
        renderWithSpaces(
          <>
            <SpaceSidebarNav active={false} />
            <Link to="/c/elsewhere">Elsewhere</Link>
            <BackButton />
          </>,
          { path: "/c/another" },
        );
        await clickPin("KPI story");
        await waitFor(() => expect(answers.has("kpi")).toBe(true));
        const kpi = within(screen.getByRole("list", { name: "Pinned spaces" })).getByRole("link", {
          name: "KPI story",
        });
        expect(kpi).toHaveAttribute("aria-busy", "true");
        fireEvent.click(screen.getByRole("link", { name: "Elsewhere" }));
        const location = screen.getByLabelText("location");
        expect(location).toHaveTextContent(/^\/c\/elsewhere$/);
        // The open is over: its row stops showing the wait before any answer comes.
        expect(kpi).not.toHaveAttribute("aria-busy");
        expect(screen.queryByTestId("pinned-space-opening")).toBeNull();
        // Back returns to the page the pin was clicked on: leaving it still ended the open.
        if (goBack) fireEvent.click(screen.getByRole("button", { name: "Back" }));
        expect(kpi).not.toHaveAttribute("aria-busy");
        expect(location).toHaveTextContent(stays);
        // Its answer names the page the viewer went to: the space still doesn't take it over.
        await act(async () => answers.get("kpi")?.("elsewhere"));
        expect(location).toHaveTextContent(stays);
        expect(linkSpaceToSession).not.toHaveBeenCalled();
        expect(useSpaceRailRequest.getState().requested).toBeNull();
      },
    );

    it.each([
      ["stays there", false, /^\/c\/elsewhere$/],
      ["comes Back", true, /^\/c\/another$/],
    ])(
      "doesn't show the space's page after a failure once the viewer left, and %s",
      async (_, goBack, stays) => {
        let fail: (error: Error) => void = () => {};
        vi.mocked(getSpace).mockImplementation(
          () =>
            new Promise((_resolve, reject) => {
              fail = reject;
            }),
        );
        renderWithSpaces(
          <>
            <SpaceSidebarNav active={false} />
            <Link to="/c/elsewhere">Elsewhere</Link>
            <BackButton />
          </>,
          { path: "/c/another" },
        );
        await clickPin("KPI story");
        await waitFor(() => expect(getSpace).toHaveBeenCalledWith("kpi", expect.anything()));
        fireEvent.click(screen.getByRole("link", { name: "Elsewhere" }));
        expect(screen.queryByTestId("pinned-space-opening")).toBeNull();
        if (goBack) fireEvent.click(screen.getByRole("button", { name: "Back" }));
        expect(screen.queryByTestId("pinned-space-opening")).toBeNull();
        await act(async () => fail(new Error("gone")));
        expect(screen.getByLabelText("location")).toHaveTextContent(stays);
      },
    );
  });

  it("shows a pinned space's own page when it can't be opened", async () => {
    vi.mocked(getSpaceShelf).mockResolvedValue({
      pinned: [{ id: "kpi", name: "KPI story" }],
      hasOwned: true,
    });
    vi.mocked(getSpace).mockRejectedValue(new Error("gone"));
    renderWithSpaces(<SpaceSidebarNav active={false} />, { path: "/c/another" });
    const pinned = await screen.findByRole("list", { name: "Pinned spaces" });
    fireEvent.click(within(pinned).getByRole("link", { name: "KPI story" }));
    // That page says why and offers Retry.
    const location = screen.getByLabelText("location");
    await waitFor(() => expect(location).toHaveTextContent(/^\/space\/kpi$/));
    expect(location).toHaveAttribute("data-state", JSON.stringify({ inApp: true }));
  });

  describe("many pinned spaces", () => {
    const pins = Array.from({ length: 10 }, (_, index) => ({
      id: `pin-${index}`,
      name: `Space ${index}`,
    }));
    // jsdom lays nothing out: each row is 44px tall, and the list shows three and a half rows.
    const ROW = 44;
    const VISIBLE = ROW * 3.5;
    const layout = {
      offsetTop(this: HTMLElement) {
        if (this.tagName !== "LI" || !this.parentElement) return 0;
        return [...this.parentElement.children].indexOf(this) * ROW;
      },
      offsetHeight(this: HTMLElement) {
        return this.tagName === "LI" ? ROW : 0;
      },
      clientHeight(this: HTMLElement) {
        return this.tagName === "UL" ? VISIBLE : 0;
      },
    };
    beforeEach(() => {
      for (const [name, get] of Object.entries(layout)) {
        vi.spyOn(HTMLElement.prototype, name as keyof typeof layout, "get").mockImplementation(
          get as never,
        );
      }
      vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: pins, hasOwned: true });
      // These journeys only need a clicked row to become current, not a session to open: with
      // its details unreadable, a click shows the space's own page, which makes the row current.
      vi.mocked(getSpace).mockRejectedValue(new Error("unavailable"));
    });
    afterEach(() => vi.restoreAllMocks());

    it("scroll the open space's row into view, down or up", async () => {
      renderWithSpaces(<SpaceSidebarNav active />, { path: "/space/pin-8" });
      const pinned = await screen.findByRole("list", { name: "Pinned spaces" });
      expect(pinned).toHaveClass("overflow-y-auto");
      expect(within(pinned).getByRole("link", { name: "Space 8" })).toHaveAttribute(
        "aria-current",
        "page",
      );
      // The ninth row's bottom edge sits at the list's bottom edge.
      expect(pinned.scrollTop).toBe(ROW * 9 - VISIBLE);

      fireEvent.click(within(pinned).getByRole("link", { name: "Space 0" }));
      await waitFor(() =>
        expect(within(pinned).getByRole("link", { name: "Space 0" })).toHaveAttribute(
          "aria-current",
          "page",
        ),
      );
      // The first row, above the shown rows, comes back to the list's top edge.
      expect(pinned.scrollTop).toBe(0);
    });

    it("scroll the open space's row into view again when spaces come back", async () => {
      const nav = (spaces: boolean) => (
        <CapabilitiesProvider info={spaces ? SPACES_INFO : SERVER_INFO_OFFLINE_FALLBACK}>
          <SpaceSidebarNav active />
        </CapabilitiesProvider>
      );
      const { rerender } = renderWithSpaces(nav(true), { path: "/space/pin-8" });
      await waitFor(() =>
        expect(screen.getByRole("list", { name: "Pinned spaces" }).scrollTop).toBe(
          ROW * 9 - VISIBLE,
        ),
      );

      rerender(nav(false));
      expect(screen.queryByRole("list", { name: "Pinned spaces" })).toBeNull();
      // The shelf stays cached and the open space is the same, but the list is a new one.
      rerender(nav(true));
      expect(screen.getByRole("list", { name: "Pinned spaces" }).scrollTop).toBe(ROW * 9 - VISIBLE);
    });

    it("leave the list where it is when the open space's row is already in view", async () => {
      renderWithSpaces(<SpaceSidebarNav active={false} />);
      const pinned = await screen.findByRole("list", { name: "Pinned spaces" });
      // The reader scrolled down a row: rows 1 to 4 show.
      pinned.scrollTop = ROW;

      fireEvent.click(within(pinned).getByRole("link", { name: "Space 2" }));
      await waitFor(() =>
        expect(within(pinned).getByRole("link", { name: "Space 2" })).toHaveAttribute(
          "aria-current",
          "page",
        ),
      );
      expect(pinned.scrollTop).toBe(ROW);
    });
  });

  describe("folding and paging the pinned spaces, as a project folder's sessions", () => {
    const pins = Array.from({ length: 12 }, (_, index) => ({
      id: `pin-${index}`,
      name: `Space ${index}`,
    }));
    const pinNames = () =>
      within(screen.getByRole("list", { name: "Pinned spaces" }))
        .getAllByRole("link")
        .map((link) => link.textContent);
    const chevron = () =>
      screen
        .getByRole("link", { name: "Spaces" })
        .querySelector("[data-section-toggle].md\\:flex") as HTMLElement;
    beforeEach(() => {
      vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: pins, hasOwned: true });
    });

    it("folds the pins from Space's chevron without leaving the page, and remembers it", async () => {
      const onNavigate = vi.fn();
      const view = renderWithSpaces(<SpaceSidebarNav active={false} onNavigate={onNavigate} />);
      await screen.findByRole("list", { name: "Pinned spaces" });
      fireEvent.click(screen.getByTestId("pinned-spaces-show-more"));
      const spaces = screen.getByRole("link", { name: "Spaces" });
      expect(spaces).toHaveAttribute("aria-expanded", "true");

      fireEvent.click(chevron());
      expect(spaces).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByRole("list", { name: "Pinned spaces" })).toBeNull();
      expect(onNavigate).not.toHaveBeenCalled();
      expect(screen.getByLabelText("location")).toHaveTextContent(/^\/$/);
      expect(localStorage.getItem(PINNED_SPACES_COLLAPSED_STORAGE_KEY)).toBe("true");
      // Expanding again, in the same mount, starts from the first page.
      fireEvent.click(chevron());
      expect(pinNames()).toHaveLength(5);
      // The trailing chevron of touch layouts toggles too.
      fireEvent.click(spaces.querySelector("[data-section-toggle].md\\:hidden") as HTMLElement);
      expect(spaces).toHaveAttribute("aria-expanded", "false");
      // The icon itself is not a toggle: on touch layouts it shows, and opens Spaces.
      const icon = spaces.querySelector("svg.ui-icon") as SVGElement;
      expect(icon.closest("[data-section-toggle]")).toBeNull();
      fireEvent.click(icon);
      expect(onNavigate).toHaveBeenCalledTimes(1);
      expect(screen.getByLabelText("location")).toHaveTextContent("/space");
      expect(spaces).toHaveAttribute("aria-expanded", "false");
      view.unmount();

      // Still folded on the next load; expanding starts from the first page again.
      renderWithSpaces(<SpaceSidebarNav active={false} />);
      await waitFor(() =>
        expect(screen.getByRole("link", { name: "Spaces" })).toHaveAttribute(
          "aria-expanded",
          "false",
        ),
      );
      fireEvent.click(chevron());
      await screen.findByRole("list", { name: "Pinned spaces" });
      expect(pinNames()).toHaveLength(5);

      // Left folds and Right unfolds, each only when it changes something.
      const reloaded = screen.getByRole("link", { name: "Spaces" });
      fireEvent.keyDown(reloaded, { key: "ArrowLeft" });
      expect(reloaded).toHaveAttribute("aria-expanded", "false");
      fireEvent.keyDown(reloaded, { key: "ArrowLeft" });
      expect(reloaded).toHaveAttribute("aria-expanded", "false");
      fireEvent.keyDown(reloaded, { key: "ArrowRight" });
      expect(reloaded).toHaveAttribute("aria-expanded", "true");
    });

    it("still folds and unfolds when storage refuses the write", async () => {
      const refused = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new DOMException("Storage is full", "QuotaExceededError");
      });
      try {
        renderWithSpaces(<SpaceSidebarNav active={false} />);
        await screen.findByRole("list", { name: "Pinned spaces" });
        const spaces = screen.getByRole("link", { name: "Spaces" });

        fireEvent.click(chevron());
        expect(spaces).toHaveAttribute("aria-expanded", "false");
        expect(screen.queryByRole("list", { name: "Pinned spaces" })).toBeNull();
        expect(localStorage.getItem(PINNED_SPACES_COLLAPSED_STORAGE_KEY)).toBeNull();
        fireEvent.keyDown(spaces, { key: "ArrowRight" });
        expect(spaces).toHaveAttribute("aria-expanded", "true");
        expect(pinNames()).toHaveLength(5);
      } finally {
        refused.mockRestore();
      }
    });

    it("keeps the open space listed while folded", async () => {
      localStorage.setItem(PINNED_SPACES_COLLAPSED_STORAGE_KEY, "true");
      renderWithSpaces(<SpaceSidebarNav active />, { path: "/space/pin-6" });
      await screen.findByRole("list", { name: "Pinned spaces" });
      expect(pinNames()).toEqual(["Space 6"]);
      expect(screen.queryByTestId("pinned-spaces-show-more")).toBeNull();
    });

    describe("the state of the pins it hides", () => {
      // The last two pins, past the first page, share one session waiting on one approval.
      const sharedSession = {
        id: "shared-session",
        title: "Shared space session",
        created_at: 1_700_000_000,
        updated_at: 1_700_000_000,
        status: "idle",
        pending_elicitations_count: 1,
      } as Conversation;
      const sharing = new Set([`pin-${pins.length - 2}`, `pin-${pins.length - 1}`]);
      const sharedRows = [sharedSession];
      function Sidebar({ rows = sharedRows }: { rows?: Conversation[] }) {
        const sidebar = useMemo(() => ({ loadedRows: rows }) as never, [rows]);
        return (
          <SidebarDataContext.Provider value={sidebar}>
            <SpaceSidebarNav active={false} />
          </SidebarDataContext.Provider>
        );
      }
      beforeEach(() => {
        vi.mocked(getSpaceSession).mockImplementation(async (spaceId) =>
          sharing.has(spaceId) ? "shared-session" : null,
        );
      });
      const hiddenState = () =>
        within(screen.getByTestId("pinned-spaces-hidden-state")).getByTestId("session-state-badge");

      it("shows on Show more, counting a shared session once, then on the pins once listed", async () => {
        renderWithSpaces(<Sidebar />);
        const showMore = await screen.findByTestId("pinned-spaces-show-more");
        const names = (count: number) => pins.slice(0, count).map((pin) => pin.name);
        expect(pinNames()).toEqual(names(5));
        expect(showMore.closest("li")).toContainElement(
          await screen.findByTestId("pinned-spaces-hidden-state"),
        );
        await waitFor(() => expect(hiddenState()).toHaveAttribute("data-state", "awaiting"));
        expect(hiddenState()).toHaveAccessibleName("1 approval prompt waiting");

        // Five more, and the shared session's pins, the last two, are still hidden.
        fireEvent.click(showMore);
        expect(pinNames()).toEqual(names(10));
        await waitFor(() =>
          expect(hiddenState()).toHaveAccessibleName("1 approval prompt waiting"),
        );

        fireEvent.click(screen.getByTestId("pinned-spaces-show-more"));
        expect(pinNames()).toEqual(names(12));
        expect(screen.queryByTestId("pinned-spaces-show-more")).toBeNull();
        expect(screen.queryByTestId("pinned-spaces-hidden-state")).toBeNull();
        await waitFor(() =>
          expect(screen.getAllByTestId("pinned-space-session-state")).toHaveLength(2),
        );
      });

      it("follows read state, and leaves out the unread dot of a chat on screen", async () => {
        localStorage.setItem(PINNED_SPACES_COLLAPSED_STORAGE_KEY, "true");
        // The session finished a turn the viewer hasn't read.
        const finished = {
          ...sharedSession,
          pending_elicitations_count: 0,
          updated_at: 1_700_000_100,
        };
        seedRunUnreadBaseline(finished.id, finished.updated_at);
        const elsewhere = renderWithSpaces(<Sidebar rows={[finished]} />);
        await waitFor(() => expect(hiddenState()).toHaveAttribute("data-state", "unseen"));
        // Reading it, with nothing else in the sidebar changing, takes the dot away.
        act(() => markConversationRead(finished.id, finished.updated_at));
        expect(screen.queryByTestId("pinned-spaces-hidden-state")).toBeNull();
        elsewhere.unmount();

        // With its chat on screen, new messages are being read: no dot, as its pinned row shows.
        resetReadStateForTests();
        seedRunUnreadBaseline(finished.id, finished.updated_at);
        const open = renderWithSpaces(<Sidebar rows={[finished]} />, { path: `/c/${finished.id}` });
        await waitFor(() =>
          expect(open.queryClient.getQueryData(spaceSessionKey(`pin-${pins.length - 1}`))).toBe(
            finished.id,
          ),
        );
        expect(screen.queryByTestId("pinned-spaces-hidden-state")).toBeNull();
        // Unless the viewer marked it unread.
        act(() => markConversationUnread(finished.id, finished.updated_at));
        expect(hiddenState()).toHaveAttribute("data-state", "unseen");
      });

      it("shows an open chat's live turn over a stale background row, as its pinned row does", async () => {
        localStorage.setItem(PINNED_SPACES_COLLAPSED_STORAGE_KEY, "true");
        const background = {
          ...sharedSession,
          pending_elicitations_count: 0,
          background_work_running: true,
        };
        const initialChat = useChatStore.getState();
        try {
          renderWithSpaces(<Sidebar rows={[background]} />, { path: `/c/${background.id}` });
          await waitFor(() =>
            expect(hiddenState()).toHaveAccessibleName("Working in the background"),
          );
          // A turn starts from another window: the open chat hears it before the list row.
          act(() =>
            useChatStore.setState({ conversationId: background.id, sessionStatus: "running" }),
          );
          expect(hiddenState()).toHaveAccessibleName("Session running");
          act(() => useChatStore.setState({ sessionStatus: "idle" }));
          expect(hiddenState()).toHaveAccessibleName("Working in the background");
        } finally {
          act(() => useChatStore.setState(initialChat, true));
        }
      });

      it("drops the unread dot of a session in a project the viewer mutes", async () => {
        localStorage.setItem(PINNED_SPACES_COLLAPSED_STORAGE_KEY, "true");
        const filed = {
          ...sharedSession,
          pending_elicitations_count: 0,
          updated_at: 1_700_000_100,
          project_id: "project-1",
        };
        seedRunUnreadBaseline(filed.id, filed.updated_at);
        try {
          renderWithSpaces(<Sidebar rows={[filed]} />);
          await waitFor(() => expect(hiddenState()).toHaveAttribute("data-state", "unseen"));
          // The session rows stay as they are; only the project's mute changes.
          act(() => setMutedProjects([{ id: "project-1", name: "Launch", muted: true }], null));
          expect(screen.queryByTestId("pinned-spaces-hidden-state")).toBeNull();
          act(() => setMutedProjects([], null));
          expect(hiddenState()).toHaveAttribute("data-state", "unseen");
        } finally {
          act(() => setMutedProjects([], null));
        }
      });

      it("shows on Space while folded, counting a shared session once", async () => {
        localStorage.setItem(PINNED_SPACES_COLLAPSED_STORAGE_KEY, "true");
        renderWithSpaces(<Sidebar />);
        await waitFor(() => expect(hiddenState()).toHaveAttribute("data-state", "awaiting"));
        expect(hiddenState()).toHaveAccessibleName("1 approval prompt waiting");
        expect(
          screen.getByTestId("pinned-spaces-hidden-state").closest('[aria-label="Pinned spaces"]'),
        ).toBeNull();
        fireEvent.click(chevron());
        expect(screen.getByTestId("pinned-spaces-hidden-state").closest("li")).not.toBeNull();
      });
    });
  });

  it("marks Space active on its pages, with no chevron while nothing is pinned", async () => {
    vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: [], hasOwned: false });
    const { queryClient } = renderWithSpaces(<SpaceSidebarNav active />, { path: "/space" });
    await waitFor(() => expect(queryClient.getQueryData(SPACE_SHELF_KEY)).toBeDefined());
    const spaces = screen.getByRole("link", { name: "Spaces" });
    expect(spaces).toHaveAttribute("aria-current", "page");
    expect(spaces).not.toHaveAttribute("aria-expanded");
    expect(spaces.querySelector("[data-section-toggle]")).toBeNull();
    expect(screen.queryByRole("list", { name: "Pinned spaces" })).toBeNull();
  });
  it("shows nothing while the server has no spaces", () => {
    renderWithSpaces(<SpaceSidebarNav active={false} />, { info: SERVER_INFO_OFFLINE_FALLBACK });
    expect(screen.queryByRole("link", { name: "Spaces" })).toBeNull();
    expect(getSpaceShelf).not.toHaveBeenCalled();
    expect(getSpaceSession).not.toHaveBeenCalled();
  });

  it("renders nothing while the viewer hides Spaces, and still syncs a session's spaces", async () => {
    vi.mocked(getSpaceShelf).mockResolvedValue({
      pinned: [{ id: "board", name: "Launch board" }],
      hasOwned: true,
    });
    const linked = [spaceFixture({ id: "board" })];
    vi.mocked(linkSpaceToSession).mockResolvedValue(linked);
    const { queryClient } = renderWithSpaces(<SpaceSidebarNav active={false} hidden />);

    await act(() => openSpaceInSession("board", "session-1", () => {}));
    expect(queryClient.getQueryData(sessionSpacesKey("session-1"))).toEqual(linked);
    expect(screen.queryByRole("link", { name: "Spaces" })).toBeNull();
    expect(screen.queryByRole("list", { name: "Pinned spaces" })).toBeNull();
  });

  describe("a pinned space's session state", () => {
    const session = (fields: Partial<Conversation>) =>
      ({
        id: "session-1",
        title: "Launch board session",
        created_at: 1_700_000_000,
        updated_at: 1_700_000_000,
        status: "idle",
        ...fields,
      }) as Conversation;
    function Sidebar({ rows }: { rows: Conversation[] }) {
      const sidebar = useMemo(() => ({ loadedRows: rows }) as never, [rows]);
      return (
        <SidebarDataContext.Provider value={sidebar}>
          <SpaceSidebarNav active={false} />
        </SidebarDataContext.Provider>
      );
    }
    const withRows = (rows: Conversation[], path = "/") =>
      renderWithSpaces(<Sidebar rows={rows} />, { path });
    // The row has read its space's session: a missing badge is then an answer, not a wait.
    const sessionKnown = (queryClient: QueryClient) =>
      waitFor(() => expect(queryClient.getQueryData(spaceSessionKey("board"))).toBe("session-1"));
    const stateOf = async (name: string) => {
      const pinned = await screen.findByRole("list", { name: "Pinned spaces" });
      const row = within(pinned).getByRole("link", { name }).closest("li") as HTMLElement;
      return within(row).queryByTestId("session-state-badge");
    };

    beforeEach(() => {
      vi.mocked(getSpaceShelf).mockResolvedValue({
        pinned: [
          { id: "board", name: "Launch board" },
          { id: "kpi", name: "KPI story" },
        ],
        hasOwned: true,
      });
      vi.mocked(getSpaceSession).mockImplementation(async (spaceId) =>
        spaceId === "board" ? "session-1" : null,
      );
    });

    it("ends the row with its space session's state, as the session's own row does", async () => {
      withRows([session({ status: "running" })]);

      await waitFor(async () =>
        expect(await stateOf("Launch board")).toHaveAttribute("data-state", "running"),
      );
      // The link is still named by the space alone.
      expect(screen.getByRole("link", { name: "Launch board" })).toBeInTheDocument();
      // A space with no session shows nothing.
      expect(await stateOf("KPI story")).toBeNull();
    });

    it("shows a session waiting for an answer as the tag a session's row shows", async () => {
      withRows([session({ pending_elicitations_count: 2 })]);

      await waitFor(async () =>
        expect(await stateOf("Launch board")).toHaveAttribute("data-state", "awaiting"),
      );
      expect(screen.getByTestId("pinned-space-session-state")).toHaveAttribute(
        "data-marker",
        "tag",
      );
    });

    it("shows nothing for an idle session, or one the sidebar has not loaded", async () => {
      const idle = withRows([session({ status: "idle" })]);
      await sessionKnown(idle.queryClient);
      expect(await stateOf("Launch board")).toBeNull();
      idle.unmount();

      const unloaded = withRows([session({ id: "another-session", status: "running" })]);
      await sessionKnown(unloaded.queryClient);
      expect(await stateOf("Launch board")).toBeNull();
    });

    it("counts the session's new messages as unseen only while its chat is off screen", async () => {
      // Updated after it was last seen: the session has output the viewer hasn't read.
      seedRunUnreadBaseline("session-1", 1_700_000_100);
      const unread = session({ updated_at: 1_700_000_100 });
      const unseen = () =>
        waitFor(async () =>
          expect(await stateOf("Launch board")).toHaveAttribute("data-state", "unseen"),
        );
      // On the session's own page its chat shows, and the messages are being read.
      const view = withRows([unread], "/c/session-1");
      await sessionKnown(view.queryClient);
      expect(await stateOf("Launch board")).toBeNull();

      // A space filling the screen covers the chat: the messages go unseen.
      act(() => setFullScreenSpace("board"));
      await unseen();
      act(() => setFullScreenSpace(null));
      await waitFor(async () => expect(await stateOf("Launch board")).toBeNull());

      // So does the space that started the session, until the session shows it itself.
      act(() => noteSpaceHandoffCover("session-1"));
      await unseen();
      view.unmount();
    });

    it("counts them as unseen on a link that opens a space full screen, before it has", async () => {
      seedRunUnreadBaseline("session-1", 1_700_000_100);
      const view = withRows([session({ updated_at: 1_700_000_100 })], "/c/session-1?space=board");
      await sessionKnown(view.queryClient);
      await waitFor(async () =>
        expect(await stateOf("Launch board")).toHaveAttribute("data-state", "unseen"),
      );
    });

    it("keeps what it reads after the space is shown to a session over a lookup asked before it", async () => {
      vi.mocked(linkSpaceToSession).mockResolvedValue([]);
      let answerFirstLookup: (sessionId: string | null) => void = () => {};
      let lookups = 0;
      vi.mocked(getSpaceSession).mockImplementation((spaceId) => {
        if (spaceId !== "kpi") return Promise.resolve(null);
        lookups += 1;
        return lookups === 1
          ? new Promise((resolve) => {
              answerFirstLookup = resolve;
            })
          : Promise.resolve("session-2");
      });
      withRows([session({ id: "session-2", status: "running" })]);
      await waitFor(() => expect(lookups).toBe(1));

      await act(() => openSpaceInSession("kpi", "session-2", () => {}));
      await waitFor(async () =>
        expect(await stateOf("KPI story")).toHaveAttribute("data-state", "running"),
      );

      // The row's first lookup answers last, with what was true before the show.
      await act(async () => {
        answerFirstLookup(null);
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        });
      });
      expect(await stateOf("KPI story")).toHaveAttribute("data-state", "running");
    });

    it("does not read again when the space is shown beside the session it already has", async () => {
      vi.mocked(linkSpaceToSession).mockResolvedValue([]);
      const view = withRows([session({ status: "running" })]);
      await sessionKnown(view.queryClient);
      const reads = vi.mocked(getSpaceSession).mock.calls.length;

      await act(async () => {
        await openSpaceInSession("board", "session-1", () => {});
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        });
      });

      expect(getSpaceSession).toHaveBeenCalledTimes(reads);
      expect(await stateOf("Launch board")).toHaveAttribute("data-state", "running");
    });

    it("does not read the space's session again when the space is hidden from a session", async () => {
      vi.mocked(linkSpaceToSession).mockResolvedValue([]);
      function Hide() {
        const hide = useShowSpaceInSession();
        return (
          <button
            type="button"
            onClick={() => hide.mutate({ spaceId: "board", sessionId: "session-1", shown: false })}
          >
            Hide
          </button>
        );
      }
      const view = renderWithSpaces(
        <>
          <SpaceSidebarNav active={false} />
          <Hide />
        </>,
      );
      await sessionKnown(view.queryClient);
      const reads = vi.mocked(getSpaceSession).mock.calls.length;

      fireEvent.click(screen.getByRole("button", { name: "Hide" }));
      await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalled());
      await act(async () => {
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        });
      });

      expect(getSpaceSession).toHaveBeenCalledTimes(reads);
    });

    it("reads the space's session again once the space is shown beside a session to take its actions", async () => {
      vi.mocked(linkSpaceToSession).mockResolvedValue([]);
      withRows([session({ id: "session-2", status: "running" })]);
      await waitFor(() => expect(getSpaceSession).toHaveBeenCalledWith("kpi", expect.anything()));
      expect(await stateOf("KPI story")).toBeNull();

      vi.mocked(getSpaceSession).mockImplementation(async (spaceId) =>
        spaceId === "kpi" ? "session-2" : null,
      );
      await act(() => openSpaceInSession("kpi", "session-2", () => {}));

      await waitFor(async () =>
        expect(await stateOf("KPI story")).toHaveAttribute("data-state", "running"),
      );
    });
  });
});
