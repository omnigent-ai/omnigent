import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  deleteSpace,
  discardUnbuiltSpace,
  getSpace,
  getSpaceSession,
  getSpaceShelf,
  linkSpaceToSession,
  listSharedSpaces,
  listSpaces,
  pinSpace,
} from "@/spaces/api/spaceApi";
import { SpaceListPage } from "./SpaceListPage";
import { SPACES_INFO, renderWithSpaces, spaceFixture } from "./testUtils";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

// New space chooses where its session runs; those controls have their own tests.
vi.mock("@/components/sessionStart/SessionStartFields", () => ({
  useSessionStart: () => ({ ready: true, create: vi.fn() }),
}));
vi.mock("@/components/sessionStart/SessionStartControls", () => ({
  SessionStartWorkspaceBar: () => null,
  SessionStartPickers: () => <div data-testid="session-start-pickers" />,
  SessionStartNotices: () => null,
}));
vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  listSpaces: vi.fn(),
  listSharedSpaces: vi.fn(),
  deleteSpace: vi.fn(),
  discardUnbuiltSpace: vi.fn(),
  getSpace: vi.fn(),
  getSpaceSession: vi.fn(),
  getSpaceShelf: vi.fn(),
  linkSpaceToSession: vi.fn(),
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

    // The list stays while the space's session is looked up, then that session opens with the
    // space full screen, without the space's own page covering the screen first.
    let answer: (sessionId: string) => void = () => {};
    vi.mocked(getSpaceSession).mockReturnValue(
      new Promise<string>((resolve) => {
        answer = resolve;
      }),
    );
    vi.mocked(linkSpaceToSession).mockResolvedValue([]);
    const open = within(yours).getByRole("button", { name: "Open Launch board" });
    fireEvent.click(open);
    await waitFor(() => expect(getSpaceSession).toHaveBeenCalledWith("board"));
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/space$/);
    expect(open).toHaveAttribute("aria-busy", "true");
    expect(screen.getByTestId("space-row-opening")).toBeInTheDocument();
    act(() => answer("session-board"));
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("/c/session-board?space=board"),
    );
  });

  it("badges a template among the viewer's spaces, and only a template", async () => {
    vi.mocked(listSpaces).mockResolvedValue([
      BOARD,
      { ...spaceFixture({ id: "course", name: "Onboarding course" }), share_mode: "template" },
    ]);
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    const yours = await screen.findByTestId("spaces-list");
    const template = within(yours).getByRole("button", { name: "Open Onboarding course" });
    expect(
      within(template.closest("[data-testid='space-row']") as HTMLElement).getByText("Template"),
    ).toBeInTheDocument();
    const board = within(yours).getByRole("button", { name: "Open Launch board" });
    expect(
      within(board.closest("[data-testid='space-row']") as HTMLElement).queryByText("Template"),
    ).toBeNull();
  });

  it("deletes a space after confirming", async () => {
    vi.mocked(deleteSpace).mockResolvedValue(undefined);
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
    // The empty state uses the same definition of a space as the New space dialog.
    expect(screen.getByText(/A space is a small app you build with an agent/)).toBeInTheDocument();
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

  describe("a Resume and an Open that overlap", () => {
    const draft = spaceFixture({
      id: "watch",
      name: "Checkout watch",
      published_revision: null,
      draft: { description: "Watch our checkout error rate" },
    });
    let answerDraft: (space: typeof draft) => void = () => {};
    let answerSession: (sessionId: string) => void = () => {};
    beforeEach(() => {
      vi.mocked(listSpaces).mockResolvedValue([BOARD, draft]);
      vi.mocked(getSpace).mockReturnValue(
        new Promise((resolve) => {
          answerDraft = resolve;
        }),
      );
      vi.mocked(getSpaceSession).mockReturnValue(
        new Promise<string>((resolve) => {
          answerSession = resolve;
        }),
      );
      vi.mocked(linkSpaceToSession).mockResolvedValue([]);
    });
    const location = () => screen.getByLabelText("location");

    it.each(["the draft", "the space"])(
      "opens the space when it was clicked after Resume, when %s answers first",
      async (first) => {
        renderWithSpaces(<SpaceListPage />, { path: "/space" });
        fireEvent.click(
          await screen.findByRole("button", { name: "Resume building Checkout watch" }),
        );
        fireEvent.click(screen.getByRole("button", { name: "Open Launch board" }));
        await waitFor(() => expect(getSpaceSession).toHaveBeenCalledWith("board"));
        if (first === "the draft") {
          await act(async () => answerDraft(draft));
          expect(location()).toHaveTextContent(/^\/space$/);
          act(() => answerSession("session-board"));
        } else {
          act(() => answerSession("session-board"));
          await waitFor(() => expect(location()).toHaveTextContent("/c/session-board?space=board"));
          await act(async () => answerDraft(draft));
        }
        await waitFor(() => expect(location()).toHaveTextContent("/c/session-board?space=board"));
      },
    );

    it("resumes the build when Resume was clicked after the space", async () => {
      renderWithSpaces(<SpaceListPage />, { path: "/space" });
      fireEvent.click(await screen.findByRole("button", { name: "Open Launch board" }));
      await waitFor(() => expect(getSpaceSession).toHaveBeenCalledWith("board"));
      fireEvent.click(screen.getByRole("button", { name: "Resume building Checkout watch" }));
      // The space's spinner gives way to the newer action at once.
      expect(screen.queryByTestId("space-row-opening")).toBeNull();
      await act(async () => answerSession("session-board"));
      expect(location()).toHaveTextContent(/^\/space$/);
      act(() => answerDraft(draft));
      await waitFor(() => expect(location()).toHaveTextContent("space_start=watch"));
    });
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

  it("discards a draft after confirming, and the list drops it", async () => {
    const draft = spaceFixture({
      id: "watch",
      name: "Checkout watch",
      published_revision: null,
      draft: { description: "Watch our checkout error rate" },
    });
    vi.mocked(listSpaces).mockResolvedValue([draft]);
    vi.mocked(discardUnbuiltSpace).mockResolvedValue(true);
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    fireEvent.pointerDown(
      await screen.findByRole("button", { name: "Actions for Checkout watch" }),
      { button: 0, ctrlKey: false },
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: "Discard draft" }));
    const dialog = await screen.findByRole("dialog", { name: "Discard draft?" });
    expect(dialog).toHaveTextContent("removes it for everyone it is shared with");
    expect(dialog).toHaveTextContent("Sessions that worked on it are kept.");
    expect(dialog).toHaveTextContent("This can’t be undone.");
    // The server no longer lists the draft once it is discarded.
    vi.mocked(listSpaces).mockResolvedValue([]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Discard draft" }));

    await waitFor(() => expect(discardUnbuiltSpace).toHaveBeenCalledWith("watch"));
    expect(deleteSpace).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Resume building Checkout watch" })).toBeNull(),
    );
  });

  it("says the delete can't be undone and deletes the space", async () => {
    vi.mocked(deleteSpace).mockResolvedValue(undefined);
    renderWithSpaces(<SpaceListPage />, { path: "/space" });
    fireEvent.pointerDown(await screen.findByRole("button", { name: "Actions for Launch board" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete space" }));
    const dialog = await screen.findByRole("dialog", { name: "Delete space?" });
    expect(dialog).toHaveTextContent("This can’t be undone.");
    vi.mocked(listSpaces).mockResolvedValue([DRAFT]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete space" }));
    await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith("board"));
    expect(screen.queryByRole("button", { name: "Open Launch board" })).toBeNull();
  });
  it("doesn't reopen an older draft when a newer Resume has been asked for", async () => {
    const older = spaceFixture({
      id: "older",
      name: "Older draft",
      published_revision: null,
      draft: { description: "Older description" },
    });
    const newer = spaceFixture({
      id: "newer",
      name: "Newer draft",
      published_revision: null,
      draft: { description: "Newer description" },
    });
    vi.mocked(listSpaces).mockResolvedValue([older, newer]);
    let answerOlder: (space: SpaceApiModule.Space) => void = () => {};
    vi.mocked(getSpace).mockImplementation((id: string) =>
      id === "older"
        ? new Promise<SpaceApiModule.Space>((resolve) => {
            answerOlder = resolve;
          })
        : Promise.resolve(newer),
    );
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    fireEvent.click(await screen.findByRole("button", { name: "Resume building Older draft" }));
    fireEvent.click(screen.getByRole("button", { name: "Resume building Newer draft" }));
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("space_start=newer"),
    );
    // The older request answers last; the list must stay on the newer draft's build.
    answerOlder(older);
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(screen.getByLabelText("location")).toHaveTextContent("space_start=newer");
    expect(screen.getByLabelText("location")).not.toHaveTextContent("space_start=older");
  });

  it("doesn't open the build when the server can't say what the draft is now", async () => {
    vi.mocked(listSpaces).mockResolvedValue([
      spaceFixture({
        id: "watch",
        name: "Checkout watch",
        published_revision: null,
        draft: { description: "Watch" },
      }),
    ]);
    vi.mocked(getSpace).mockRejectedValue(new Error("Offline"));
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    fireEvent.click(await screen.findByRole("button", { name: "Resume building Checkout watch" }));
    await waitFor(() =>
      expect(vi.mocked(toast.error)).toHaveBeenCalledWith("Couldn’t open “Checkout watch”."),
    );
    expect(screen.getByLabelText("location")).toHaveTextContent(/^\/space$/);
  });

  it("reports a discard the server kept, and keeps the row", async () => {
    vi.mocked(listSpaces).mockResolvedValue([
      spaceFixture({
        id: "watch",
        name: "Checkout watch",
        published_revision: null,
        draft: { description: "Watch" },
      }),
    ]);
    vi.mocked(discardUnbuiltSpace).mockResolvedValue(false);
    renderWithSpaces(<SpaceListPage />, { path: "/space" });

    fireEvent.pointerDown(
      await screen.findByRole("button", { name: "Actions for Checkout watch" }),
      {
        button: 0,
        ctrlKey: false,
      },
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: "Discard draft" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Discard draft?" })).getByRole("button", {
        name: "Discard draft",
      }),
    );
    await waitFor(() =>
      expect(vi.mocked(toast)).toHaveBeenCalledWith(
        "“Checkout watch” was started in a session, so it was kept.",
      ),
    );
    expect(
      screen.getByRole("button", { name: "Resume building Checkout watch" }),
    ).toBeInTheDocument();
  });
});
