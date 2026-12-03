import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  deleteSpace,
  discardUnbuiltSpace,
  getSpace,
  getSpaceShelf,
  listSharedSpaces,
  listSpaces,
  pinSpace,
  restoreSpace,
} from "@/spaces/api/spaceApi";
import { SpaceListPage } from "./SpaceListPage";
import { SPACES_INFO, renderWithSpaces, spaceFixture } from "./testUtils";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  listSpaces: vi.fn(),
  listSharedSpaces: vi.fn(),
  deleteSpace: vi.fn(),
  discardUnbuiltSpace: vi.fn(),
  getSpace: vi.fn(),
  restoreSpace: vi.fn(),
  getSpaceShelf: vi.fn(),
  pinSpace: vi.fn(),
}));
// The template thumbnails run real spaces; their frame has its own tests.
vi.mock("@/spaces/host/SpaceFrame", () => ({ SpaceFrame: () => null }));
vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }),
}));

const BOARD = spaceFixture({ id: "board", name: "Launch board" });
const DRAFT = spaceFixture({
  id: "draft",
  name: "Reading list",
  published_revision: null,
  permissions: { read: true, write_data: true, publish: true, manage: false },
});

beforeEach(() => {
  vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: [], hasOwned: true });
  vi.mocked(listSpaces).mockResolvedValue([BOARD, DRAFT]);
  vi.mocked(listSharedSpaces).mockResolvedValue([
    {
      ...spaceFixture({ id: "team", name: "Team tracker" }),
      shared_via: "group",
      owner_email: "lee@example.com",
    },
    { ...spaceFixture({ id: "kpi", name: "KPI story" }), shared_via: "user", owner_email: null },
  ]);
});

afterEach(() => vi.clearAllMocks());

/** The Undo action of the last notice a delete showed. */
function lastUndo(): () => void {
  const [, notice] = vi.mocked(toast).mock.calls.at(-1)!;
  return (notice as unknown as { action: { onClick: () => void } }).action.onClick;
}

describe("Space page", () => {
  it("lists the viewer's spaces and those shared with them, and opens one", async () => {
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    expect(screen.getByRole("heading", { level: 1, name: "Spaces" })).toBeInTheDocument();
    const yours = await screen.findByTestId("spaces-list");
    expect(within(yours).getByRole("button", { name: "Open Launch board" })).toBeInTheDocument();
    expect(within(yours).getByText("Not published yet")).toBeInTheDocument();

    const shared = await screen.findByTestId("shared-spaces-list");
    expect(
      within(shared).getByText("Shared by lee@example.com with a group you’re in"),
    ).toBeInTheDocument();
    expect(within(shared).getByText("Shared by someone")).toBeInTheDocument();
    // Newest first: the server lists them oldest first.
    expect(
      within(yours)
        .getAllByRole("button", { name: /^Open / })
        .map((button) => button.getAttribute("aria-label")),
    ).toEqual(["Open Reading list", "Open Launch board"]);
    expect(within(yours).getByText("Published")).toBeInTheDocument();
    // Only a space's managers delete it, and nobody changes the shared list's.
    expect(screen.queryByRole("button", { name: "Actions for Team tracker" })).toBeNull();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Actions for Reading list" }), {
      button: 0,
    });
    expect(await screen.findByRole("menuitem", { name: "Rename" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Delete space" })).toBeNull();
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });

    fireEvent.click(within(yours).getByRole("button", { name: "Open Launch board" }));
    expect(screen.getByLabelText("location")).toHaveTextContent("/space/board");
    // Opened from inside Omnigent, whatever key the host's router gives the entry.
    expect(screen.getByLabelText("location")).toHaveAttribute(
      "data-state",
      JSON.stringify({ keepSidebar: true }),
    );
  });

  it("deletes a space after confirming, with an Undo notice", async () => {
    vi.mocked(deleteSpace).mockResolvedValue({ restorableUntil: Date.now() / 1000 + 3600 });
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    const menu = await screen.findByRole("button", { name: "Actions for Launch board" });
    fireEvent.pointerDown(menu, { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete space" }));
    const dialog = await screen.findByRole("dialog", { name: "Delete space?" });
    expect(dialog).toHaveTextContent("Launch board");
    vi.mocked(listSpaces).mockResolvedValue([DRAFT]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete space" }));

    await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith("board"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByRole("button", { name: "Open Launch board" })).toBeNull();
    expect(vi.mocked(toast).mock.calls.at(-1)).toEqual([
      "“Launch board” deleted",
      expect.objectContaining({ action: expect.objectContaining({ label: "Undo" }) }),
    ]);

    // Undo brings the space back to the list.
    vi.mocked(listSpaces).mockResolvedValue([BOARD, DRAFT]);
    vi.mocked(restoreSpace).mockResolvedValue(BOARD);
    lastUndo()();
    await waitFor(() => expect(restoreSpace).toHaveBeenCalledWith("board"));
    expect(await screen.findByRole("button", { name: "Open Launch board" })).toBeInTheDocument();
  });

  it("says a delete can't be undone where the server can't restore the space", async () => {
    vi.mocked(deleteSpace).mockResolvedValue({ restorableUntil: null });
    renderWithSpaces(<SpaceListPage />, {
      path: "/space",
      info: { ...SPACES_INFO, space_restore: false },
    });
    fireEvent.pointerDown(await screen.findByRole("button", { name: "Actions for Launch board" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete space" }));
    const dialog = await screen.findByRole("dialog", { name: "Delete space?" });
    expect(dialog).toHaveTextContent("This can’t be undone.");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete space" }));
    await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith("board"));
    // Nothing to undo: the notice only says what was deleted.
    expect(vi.mocked(toast).mock.calls.at(-1)).toEqual(["“Launch board” deleted"]);
  });

  it("lists an unbuilt draft as one, and resumes its build with the description it was made for", async () => {
    const draft = spaceFixture({
      id: "watch",
      name: "Checkout watch",
      published_revision: null,
      draft: { description: "Watch our checkout error rate" },
    });
    vi.mocked(listSpaces).mockResolvedValue([draft]);
    vi.mocked(getSpace).mockResolvedValue(draft);
    const { unmount } = renderWithSpaces(<SpaceListPage />, { path: "/space" });

    const row = within(await screen.findByTestId("spaces-list")).getByTestId("space-row");
    expect(within(row).getByText("Draft · not built yet")).toBeInTheDocument();
    // A reload lists it the same way: the draft is the server's, not this tab's.
    unmount();
    renderWithSpaces(<SpaceListPage />, { path: "/space" });
    fireEvent.click(await screen.findByRole("button", { name: "Resume building Checkout watch" }));

    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("space_start=watch"),
    );
    const opened = new URL(screen.getByLabelText("location").textContent ?? "", "https://e.test");
    expect(opened.searchParams.get("prompt")).toMatch(/Watch our checkout error rate$/);
  });

  it("doesn't reopen a draft the server says a session has already started", async () => {
    const listed = spaceFixture({
      id: "watch",
      name: "Checkout watch",
      published_revision: null,
      draft: { description: "Watch our checkout error rate" },
    });
    vi.mocked(listSpaces).mockResolvedValue([listed]);
    // Another tab started it since this list was loaded.
    vi.mocked(getSpace).mockResolvedValue({ ...listed, draft: null });
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    fireEvent.click(await screen.findByRole("button", { name: "Resume building Checkout watch" }));
    await waitFor(() =>
      expect(vi.mocked(toast).mock.calls.at(-1)?.[0]).toMatch(/was started in a session/),
    );
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/space$/);
  });

  it("discards a draft after confirming, and the notice undoes it", async () => {
    const draft = spaceFixture({
      id: "watch",
      name: "Checkout watch",
      published_revision: null,
      draft: { description: "Watch our checkout error rate" },
    });
    vi.mocked(listSpaces).mockResolvedValue([draft]);
    vi.mocked(discardUnbuiltSpace).mockResolvedValue({ restorableUntil: Date.now() / 1000 + 3600 });
    vi.mocked(restoreSpace).mockResolvedValue(draft);
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    fireEvent.pointerDown(
      await screen.findByRole("button", { name: "Actions for Checkout watch" }),
      { button: 0, ctrlKey: false },
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: "Discard draft" }));
    const dialog = await screen.findByRole("dialog", { name: "Discard draft?" });
    // The server no longer lists the draft once it is discarded.
    vi.mocked(listSpaces).mockResolvedValue([]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Discard draft" }));

    await waitFor(() => expect(discardUnbuiltSpace).toHaveBeenCalledWith("watch"));
    expect(deleteSpace).not.toHaveBeenCalled();
    // The draft leaves the list at once, and its notice brings it back.
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Resume building Checkout watch" })).toBeNull(),
    );
    vi.mocked(listSpaces).mockResolvedValue([draft]);
    lastUndo()();
    await waitFor(() => expect(restoreSpace).toHaveBeenCalledWith("watch"));
    expect(
      await screen.findByRole("button", { name: "Resume building Checkout watch" }),
    ).toBeInTheDocument();
  });

  it("says shared spaces appear once opened where the server can't list shares", async () => {
    vi.mocked(listSpaces).mockResolvedValue([]);
    vi.mocked(listSharedSpaces).mockResolvedValue([]);
    renderWithSpaces(<SpaceListPage />, {
      path: "/space",
      // A deployment whose own access rules share spaces, with no grants kept here.
      info: {
        ...SPACES_INFO,
        space_sharing: false,
        space_shared_listing: false,
        space_shared_list: true,
      },
    });

    expect(
      await screen.findByText(
        "Nothing yet. Spaces shared with you show up here after you open their link.",
      ),
    ).toBeInTheDocument();
  });

  it("opens New space from New and from the empty state", async () => {
    vi.mocked(listSpaces).mockResolvedValue([]);
    vi.mocked(listSharedSpaces).mockResolvedValue([]);
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    expect(await screen.findByText("No spaces yet")).toBeInTheDocument();
    expect(
      screen.getByText("Nothing yet. Spaces people share with you or your groups show up here."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create space" }));
    const dialog = await screen.findByRole("dialog", { name: "New space" });
    expect(within(dialog).getByRole("textbox", { name: "Describe the space" })).toHaveFocus();
    expect(
      within(dialog).getByRole("heading", { name: "Or start from a template" }),
    ).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    fireEvent.click(screen.getByTestId("new-space-button"));
    expect(await screen.findByRole("dialog", { name: "New space" })).toBeInTheDocument();
  });

  it("explains a failed load and retries", async () => {
    vi.mocked(listSpaces).mockRejectedValueOnce(new Error("The server is unavailable."));
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn’t load your spaces");
    expect(alert).toHaveTextContent("The server is unavailable.");
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("button", { name: "Open Launch board" })).toBeInTheDocument();
  });

  it("pins a space from its row", async () => {
    vi.mocked(pinSpace).mockResolvedValue({
      pinned: [{ id: "board", name: "Launch board" }],
      hasOwned: true,
    });
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    const menu = await screen.findByRole("button", { name: "Actions for Launch board" });
    await waitFor(() => expect(getSpaceShelf).toHaveBeenCalled());
    fireEvent.pointerDown(menu, { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Pin to sidebar" }));
    await waitFor(() => expect(pinSpace).toHaveBeenCalledWith("board", true));
    expect(await screen.findByText("Published · Pinned to sidebar")).toBeInTheDocument();
  });

  it("says so when pinning a space from its row fails", async () => {
    vi.mocked(pinSpace).mockRejectedValue(new Error("Synthetic outage"));
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    const menu = await screen.findByRole("button", { name: "Actions for Launch board" });
    await waitFor(() => expect(getSpaceShelf).toHaveBeenCalled());
    fireEvent.pointerDown(menu, { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Pin to sidebar" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Couldn’t pin the space"));
  });

  it("leaves out Shared with you where nothing can be shared", async () => {
    renderWithSpaces(<SpaceListPage />, {
      path: "/space",
      info: { ...SPACES_INFO, single_user: true },
    });
    await screen.findByTestId("spaces-list");
    expect(screen.queryByRole("heading", { name: "Shared with you" })).toBeNull();
    expect(listSharedSpaces).not.toHaveBeenCalled();
  });

  it("gives focus back to New when New space closes", async () => {
    renderWithSpaces(<SpaceListPage />, { path: "/space" });
    const newButton = await screen.findByTestId("new-space-button");
    fireEvent.click(newButton);
    const dialog = await screen.findByRole("dialog", { name: "New space" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(newButton).toHaveFocus();
  });
});
