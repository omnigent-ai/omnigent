import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useMemo } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Conversation } from "@/hooks/useConversations";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { resetReadStateForTests, seedRunUnreadBaseline } from "@/hooks/useUnseenConversations";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { resetSpaceRailRequests, setFullScreenSpace } from "@/lib/spaceRailTabs";
import { getSpaceSession, getSpaceShelf, linkSpaceToSession } from "@/spaces/api/spaceApi";
import { openSpaceInSession } from "@/spaces/host/spaceSession";
import { SpaceSidebarNav } from "./SpaceSidebarNav";
import { renderWithSpaces } from "./testUtils";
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
      const view = withRows([session({ status: "idle" })]);
      await waitFor(() => expect(getSpaceSession).toHaveBeenCalledWith("board", expect.anything()));
      expect(await stateOf("Launch board")).toBeNull();
      view.unmount();

      withRows([session({ id: "another-session", status: "running" })]);
      await waitFor(() => expect(getSpaceSession).toHaveBeenCalledTimes(4));
      expect(await stateOf("Launch board")).toBeNull();
    });

    it("counts the session's new messages as unseen only while its chat is off screen", async () => {
      // Updated after it was last seen: the session has output the viewer hasn't read.
      seedRunUnreadBaseline("session-1", 1_700_000_100);
      const unread = session({ updated_at: 1_700_000_100 });
      // On the session's own page its chat shows, and the messages are being read.
      const view = withRows([unread], "/c/session-1");
      await waitFor(() => expect(getSpaceSession).toHaveBeenCalledWith("board", expect.anything()));
      expect(await stateOf("Launch board")).toBeNull();

      // A space filling the screen covers the chat: the messages go unseen.
      act(() => setFullScreenSpace("board"));
      expect(await stateOf("Launch board")).toHaveAttribute("data-state", "unseen");
      view.unmount();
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
