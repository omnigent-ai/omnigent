import { fireEvent, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { getSpaceShelf } from "@/spaces/api/spaceApi";
import { SpaceSidebarNav } from "./SpaceSidebarNav";
import { renderWithSpaces } from "./testUtils";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSpaceShelf: vi.fn(),
}));

afterEach(() => vi.clearAllMocks());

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
    expect(location).toHaveAttribute(
      "data-state",
      JSON.stringify({ keepSidebar: true, entry: "sidebar" }),
    );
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
});
