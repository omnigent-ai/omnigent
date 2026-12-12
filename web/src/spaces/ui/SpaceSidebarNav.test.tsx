import type { QueryClient } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useMemo } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Conversation } from "@/hooks/useConversations";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { resetReadStateForTests, seedRunUnreadBaseline } from "@/hooks/useUnseenConversations";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import {
  noteSpaceHandoffCover,
  resetSpaceRailRequests,
  setFullScreenSpace,
} from "@/lib/spaceRailTabs";
import { getSpaceSession, getSpaceShelf, linkSpaceToSession } from "@/spaces/api/spaceApi";
import { openSpaceInSession } from "@/spaces/host/spaceSession";
import {
  PINNED_SPACES_COLLAPSED_STORAGE_KEY,
  PINNED_SPACES_PAGE_SIZE,
  SpaceSidebarNav,
} from "./SpaceSidebarNav";
import { spaceSessionKey, useShowSpaceInSession } from "./spaceQueries";
import { renderWithSpaces, SPACES_INFO } from "./testUtils";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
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

describe("Space in the sidebar", () => {
  it("lists the viewer's pinned spaces under Space, each opening full screen with the sidebar kept", async () => {
    vi.mocked(getSpaceShelf).mockResolvedValue({
      pinned: [
        { id: "board", name: "Launch board" },
        { id: "kpi", name: "KPI story" },
      ],
      hasOwned: true,
    });
    const onNavigate = vi.fn();
    renderWithSpaces(<SpaceSidebarNav active={false} onNavigate={onNavigate} />);

    expect(screen.getByRole("link", { name: "Spaces" })).toHaveAttribute("href", "/space");
    const pinned = await screen.findByRole("list", { name: "Pinned spaces" });
    fireEvent.click(within(pinned).getByRole("link", { name: "KPI story" }));
    expect(onNavigate).toHaveBeenCalled();
    const location = screen.getByLabelText("location");
    expect(location).toHaveTextContent("/space/kpi");
    expect(location).toHaveAttribute("data-state", JSON.stringify({ keepSidebar: true }));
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
    const pins = Array.from({ length: PINNED_SPACES_PAGE_SIZE + 2 }, (_, index) => ({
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
        .querySelector("[data-section-toggle]:not(.md\\:hidden)") as HTMLElement;
    beforeEach(() => {
      vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: pins, hasOwned: true });
    });

    it("lists a page of pins, then the rest behind Show more", async () => {
      renderWithSpaces(<SpaceSidebarNav active={false} />);
      await screen.findByRole("list", { name: "Pinned spaces" });
      expect(pinNames()).toEqual(pins.slice(0, PINNED_SPACES_PAGE_SIZE).map((pin) => pin.name));

      fireEvent.click(screen.getByTestId("pinned-spaces-show-more"));
      expect(pinNames()).toEqual(pins.map((pin) => pin.name));
      expect(screen.queryByTestId("pinned-spaces-show-more")).toBeNull();
    });

    it("lists the page that holds the open space", async () => {
      renderWithSpaces(<SpaceSidebarNav active />, {
        path: `/space/pin-${PINNED_SPACES_PAGE_SIZE}`,
      });
      await screen.findByRole("list", { name: "Pinned spaces" });
      expect(pinNames()).toEqual(pins.map((pin) => pin.name));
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
      expect(pinNames()).toHaveLength(PINNED_SPACES_PAGE_SIZE);
    });

    it("folds and unfolds with the Left and Right arrows", async () => {
      renderWithSpaces(<SpaceSidebarNav active={false} />);
      await screen.findByRole("list", { name: "Pinned spaces" });
      const spaces = screen.getByRole("link", { name: "Spaces" });
      fireEvent.keyDown(spaces, { key: "ArrowLeft" });
      expect(spaces).toHaveAttribute("aria-expanded", "false");
      fireEvent.keyDown(spaces, { key: "ArrowLeft" });
      expect(spaces).toHaveAttribute("aria-expanded", "false");
      fireEvent.keyDown(spaces, { key: "ArrowRight" });
      expect(spaces).toHaveAttribute("aria-expanded", "true");
    });

    it("keeps the open space listed while folded", async () => {
      localStorage.setItem(PINNED_SPACES_COLLAPSED_STORAGE_KEY, "true");
      renderWithSpaces(<SpaceSidebarNav active />, { path: "/space/pin-6" });
      await screen.findByRole("list", { name: "Pinned spaces" });
      expect(pinNames()).toEqual(["Space 6"]);
      expect(screen.queryByTestId("pinned-spaces-show-more")).toBeNull();
    });

    it("has no chevron without pins", async () => {
      vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: [], hasOwned: true });
      renderWithSpaces(<SpaceSidebarNav active={false} />);
      await waitFor(() => expect(getSpaceShelf).toHaveBeenCalled());
      const spaces = screen.getByRole("link", { name: "Spaces" });
      expect(spaces).not.toHaveAttribute("aria-expanded");
      expect(spaces.querySelector("[data-section-toggle]")).toBeNull();
    });

    describe("the state of the pins it hides", () => {
      const hiddenSession = {
        id: "hidden-session",
        title: "Hidden space's session",
        created_at: 1_700_000_000,
        updated_at: 1_700_000_000,
        status: "running",
      } as Conversation;
      function Sidebar() {
        const sidebar = useMemo(() => ({ loadedRows: [hiddenSession] }) as never, []);
        return (
          <SidebarDataContext.Provider value={sidebar}>
            <SpaceSidebarNav active={false} />
          </SidebarDataContext.Provider>
        );
      }
      beforeEach(() => {
        // The last pin, past the first page, has a working session.
        vi.mocked(getSpaceSession).mockImplementation(async (spaceId) =>
          spaceId === `pin-${pins.length - 1}` ? "hidden-session" : null,
        );
      });

      it("shows on Show more, then on its own row once listed", async () => {
        renderWithSpaces(<Sidebar />);
        const showMore = await screen.findByTestId("pinned-spaces-show-more");
        await waitFor(() =>
          expect(
            within(showMore.closest("li") as HTMLElement).getByTestId("session-state-badge"),
          ).toHaveAttribute("data-state", "running"),
        );
        fireEvent.click(showMore);
        expect(screen.queryByTestId("pinned-spaces-hidden-state")).toBeNull();
        expect(screen.getByTestId("pinned-space-session-state")).toBeInTheDocument();
      });

      it("shows on Space while folded", async () => {
        localStorage.setItem(PINNED_SPACES_COLLAPSED_STORAGE_KEY, "true");
        renderWithSpaces(<Sidebar />);
        await waitFor(() =>
          expect(screen.getByTestId("pinned-spaces-hidden-state")).toBeInTheDocument(),
        );
        expect(
          within(screen.getByTestId("pinned-spaces-hidden-state")).getByTestId(
            "session-state-badge",
          ),
        ).toHaveAttribute("data-state", "running");
        fireEvent.click(chevron());
        expect(screen.getByTestId("pinned-spaces-hidden-state").closest("li")).not.toBeNull();
      });
    });
  });

  it("marks Space active on its pages", () => {
    vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: [], hasOwned: false });
    renderWithSpaces(<SpaceSidebarNav active />, { path: "/space" });
    expect(screen.getByRole("link", { name: "Spaces" })).toHaveAttribute("aria-current", "page");
    expect(screen.queryByRole("list", { name: "Pinned spaces" })).toBeNull();
  });

  it("shows nothing while the server has no spaces", () => {
    renderWithSpaces(<SpaceSidebarNav active={false} />, { info: SERVER_INFO_OFFLINE_FALLBACK });
    expect(screen.queryByRole("link", { name: "Spaces" })).toBeNull();
    expect(getSpaceShelf).not.toHaveBeenCalled();
    expect(getSpaceSession).not.toHaveBeenCalled();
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
