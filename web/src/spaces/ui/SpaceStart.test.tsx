import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useNavigate } from "@/lib/routing";
import {
  type Space,
  createSpace,
  createSpaceRevision,
  deleteSpace,
  discardUnbuiltSpace,
  getSpace,
  getSpaceSession,
  linkSpaceToSession,
  publishSpaceRevision,
} from "@/spaces/api/spaceApi";
import { resetSpaceRailRequests, useSpaceRailRequest } from "@/lib/spaceRailTabs";
import { SPACE_START_PARAM } from "@/spaces/host/spacePages";
import { SPACE_INTRO, SpaceStartDialog, SpaceStartPage } from "./SpaceStart";
import { SPACES_INFO, renderWithSpaces, spaceFixture } from "./testUtils";
import { resetSpaceStarts, useAdoptStartedSpaceSession } from "./useAdoptStartedSpaceSession";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  createSpace: vi.fn(),
  deleteSpace: vi.fn(),
  getSpace: vi.fn(),
  getSpaceSession: vi.fn(),
  linkSpaceToSession: vi.fn(),
  discardUnbuiltSpace: vi.fn(),
  createSpaceRevision: vi.fn(),
  publishSpaceRevision: vi.fn(),
}));
vi.mock("@/spaces/host/SpaceFrame", () => ({
  SpaceFrame: () => <div data-testid="space-frame" />,
}));
// Where the session runs and with what has its own tests; here it is ready, or not, and starts.
const sessionStart = vi.hoisted(() => ({
  ready: true,
  create: vi.fn(),
}));
vi.mock("@/components/sessionStart/SessionStartFields", () => ({
  useSessionStart: (scope: string) => ({ ...sessionStart, scope }),
}));
vi.mock("@/components/sessionStart/SessionStartControls", () => ({
  SessionStartWorkspaceBar: () => <div data-testid="session-start-workspace-bar" />,
  SessionStartPickers: ({ start }: { start: { scope: string } }) => (
    <div data-testid="session-start-pickers" data-scope={start.scope} />
  ),
  SessionStartNotices: () => null,
}));

const CREATED = spaceFixture({
  id: "new-1",
  name: "Incident tracker",
  published_revision: null,
  draft: { description: "An incident tracker for my team" },
});

function location() {
  return new URL(screen.getByLabelText("location").textContent ?? "", "https://example.com");
}

beforeEach(() => {
  sessionStart.ready = true;
  sessionStart.create.mockResolvedValue({ session: { id: "sess_1" }, prompt: null });
  vi.mocked(linkSpaceToSession).mockResolvedValue([CREATED]);
  vi.mocked(discardUnbuiltSpace).mockResolvedValue(true);
});
afterEach(() => {
  vi.clearAllMocks();
  resetSpaceRailRequests();
  resetSpaceStarts();
});

/** The page-level hook that links a session to its space again when the session shows. */
function AdoptsStartedSessions() {
  useAdoptStartedSpaceSession();
  return null;
}

describe("New space", () => {
  it("builds the description in a session it starts, and opens it with the space beside it", async () => {
    vi.mocked(createSpace).mockResolvedValue(CREATED);
    const onOpenChange = vi.fn();
    renderWithSpaces(<SpaceStartDialog open onOpenChange={onOpenChange} />, {
      path: "/space",
    });

    const dialog = screen.getByRole("dialog", { name: "New space" });
    // Where the session runs and with what is chosen here, from New space's own last choices,
    // with the composer's controls around the description.
    expect(within(dialog).getByTestId("session-start-workspace-bar")).toBeInTheDocument();
    expect(within(dialog).getByTestId("session-start-pickers")).toHaveAttribute(
      "data-scope",
      "space-build",
    );
    const build = within(dialog).getByRole("button", { name: "Build" });
    expect(build).toBeDisabled();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "An incident tracker for my team" }),
    );
    const description = within(dialog).getByRole("textbox", { name: "Describe the space" });
    expect(description).toHaveValue("An incident tracker for my team");
    fireEvent.keyDown(description, { key: "Enter", ctrlKey: true });

    // The dialog reports its close before the router renders the new location, so wait on that.
    await waitFor(() => expect(location().pathname).toBe("/c/sess_1"));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(createSpace).toHaveBeenCalledWith(
      "An incident tracker for my team",
      "An incident tracker for my team",
      { source: "new_dialog_custom" },
    );
    // The session starts with the build instructions as its first message, sent as it opens.
    const [request] = sessionStart.create.mock.calls[0] as [
      { text: string; sendsTextOnOpen: boolean },
    ];
    expect(request.text).toMatch(/space_id new-1/);
    expect(request.text).toMatch(/An incident tracker for my team$/);
    expect(request.sendsTextOnOpen).toBe(true);
    // The space is shown beside it, which makes it the space's session, and its tab is asked for.
    expect(linkSpaceToSession).toHaveBeenCalledWith("new-1", "sess_1", true, {});
    expect(useSpaceRailRequest.getState().requested).toMatchObject({
      conversationId: "sess_1",
      key: "space:new-1",
    });
    // New session is never opened: nothing waits in a composer to be sent.
    expect(location().searchParams.get(SPACE_START_PARAM)).toBeNull();
  });

  it("waits for a place to run the session before Build", () => {
    sessionStart.ready = false;
    renderWithSpaces(<SpaceStartDialog open onOpenChange={vi.fn()} />, { path: "/space" });
    const dialog = screen.getByRole("dialog", { name: "New space" });
    const description = within(dialog).getByRole("textbox", { name: "Describe the space" });
    fireEvent.change(description, { target: { value: "A reading list" } });

    expect(within(dialog).getByRole("button", { name: "Build" })).toBeDisabled();
    fireEvent.keyDown(description, { key: "Enter", ctrlKey: true });
    expect(createSpace).not.toHaveBeenCalled();
  });

  it("builds again with the space it made when the session failed to start", async () => {
    vi.mocked(createSpace).mockResolvedValue(CREATED);
    sessionStart.create.mockRejectedValueOnce(new Error("The host went offline."));
    const onOpenChange = vi.fn();
    renderWithSpaces(<SpaceStartDialog open onOpenChange={onOpenChange} />, { path: "/space" });
    const dialog = screen.getByRole("dialog", { name: "New space" });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "A reading list" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));

    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("Couldn’t start building the space");
    expect(alert).toHaveTextContent("The host went offline.");
    // Kept for the next try, which makes no second space.
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));
    await waitFor(() => expect(location().pathname).toBe("/c/sess_1"));
    expect(createSpace).toHaveBeenCalledTimes(1);
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
  });

  it("builds an edited description as a new space, discarding the failed try's only while unbuilt", async () => {
    const second = spaceFixture({
      id: "new-2",
      name: "A launch checklist",
      published_revision: null,
    });
    vi.mocked(createSpace).mockResolvedValueOnce(CREATED).mockResolvedValueOnce(second);
    vi.mocked(linkSpaceToSession).mockResolvedValue([second]);
    sessionStart.create.mockRejectedValueOnce(new Error("The host went offline."));
    renderWithSpaces(<SpaceStartDialog open onOpenChange={vi.fn()} />, { path: "/space" });
    const dialog = screen.getByRole("dialog", { name: "New space" });
    const description = within(dialog).getByRole("textbox", { name: "Describe the space" });
    fireEvent.change(description, { target: { value: "A reading list" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));
    await within(dialog).findByRole("alert");

    fireEvent.change(description, { target: { value: "A launch checklist" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));

    await waitFor(() => expect(location().pathname).toBe("/c/sess_1"));
    // Checked on the server with the delete: another tab may have resumed the first space,
    // which an outright delete would take from it.
    expect(discardUnbuiltSpace).toHaveBeenCalledWith("new-1");
    expect(deleteSpace).not.toHaveBeenCalled();
    expect(createSpace).toHaveBeenCalledTimes(2);
    expect(linkSpaceToSession).toHaveBeenCalledWith("new-2", "sess_1", true, {});
  });

  it("links the space again when the session shows, after a link that failed, with one session and one message", async () => {
    vi.mocked(createSpace).mockResolvedValue(CREATED);
    vi.mocked(linkSpaceToSession)
      .mockRejectedValueOnce(new Error("The server is busy."))
      .mockResolvedValue([CREATED]);
    renderWithSpaces(
      <>
        <SpaceStartDialog open onOpenChange={vi.fn()} />
        <AdoptsStartedSessions />
      </>,
      { path: "/space" },
    );
    const dialog = screen.getByRole("dialog", { name: "New space" });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "A reading list" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));

    // The session opens all the same, and showing it links the space again.
    await waitFor(() => expect(location().pathname).toBe("/c/sess_1"));
    await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalledTimes(2));
    expect(linkSpaceToSession).toHaveBeenLastCalledWith("new-1", "sess_1", true, {});
    await waitFor(() =>
      expect(useSpaceRailRequest.getState().requested).toMatchObject({
        conversationId: "sess_1",
        key: "space:new-1",
      }),
    );
    // Only the link is tried again: no second session, so no second build message.
    expect(sessionStart.create).toHaveBeenCalledTimes(1);
    expect(createSpace).toHaveBeenCalledTimes(1);
  });

  it("can't be cancelled or closed while its session starts, then opens the session", async () => {
    vi.mocked(createSpace).mockResolvedValue(CREATED);
    let finishStart: (started: { session: { id: string }; prompt: null }) => void = () => {};
    sessionStart.create.mockReturnValue(
      new Promise((resolve) => {
        finishStart = resolve;
      }),
    );
    const onOpenChange = vi.fn();
    renderWithSpaces(<SpaceStartDialog open onOpenChange={onOpenChange} />, { path: "/space" });
    const dialog = screen.getByRole("dialog", { name: "New space" });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "A reading list" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));
    await waitFor(() => expect(sessionStart.create).toHaveBeenCalled());

    // The session is being created with the build message: Build can't be taken back now.
    await waitFor(() =>
      expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled(),
    );
    fireEvent.keyDown(dialog, { key: "Escape" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    expect(onOpenChange).not.toHaveBeenCalled();
    // Nor can a template start another space, which would close New space on its own.
    expect(within(dialog).getByRole("button", { name: "Blank" })).toBeDisabled();
    // A click as the browser delivers it, which a disabled group's buttons never get.
    await userEvent.click(within(dialog).getByRole("button", { name: "Blank" }));
    expect(createSpace).toHaveBeenCalledTimes(1);
    expect(onOpenChange).not.toHaveBeenCalled();

    await act(async () => {
      finishStart({ session: { id: "sess_1" }, prompt: null });
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    await waitFor(() => expect(location().pathname).toBe("/c/sess_1"));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
  });

  it("opens the session a Build started even when its page was left meanwhile, and closes no later New space", async () => {
    vi.mocked(createSpace).mockResolvedValue(CREATED);
    let finishLink: (spaces: Space[]) => void = () => {};
    vi.mocked(linkSpaceToSession).mockReturnValue(
      new Promise((resolve) => {
        finishLink = resolve;
      }),
    );
    const view = renderWithSpaces(<SpaceStartDialog open onOpenChange={vi.fn()} />, {
      path: "/space",
    });
    const dialog = screen.getByRole("dialog", { name: "New space" });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "A reading list" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));
    await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalled());

    // Its page closes it, then opens another New space, while the space is being shown there.
    view.rerender(<SpaceStartDialog open={false} onOpenChange={vi.fn()} />);
    const laterOnOpenChange = vi.fn();
    view.rerender(<SpaceStartDialog open onOpenChange={laterOnOpenChange} />);
    await act(async () => {
      finishLink([CREATED]);
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });

    // The session has the build message to send as it opens, so it opens; the space is kept.
    await waitFor(() => expect(location().pathname).toBe("/c/sess_1"));
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
    expect(laterOnOpenChange).not.toHaveBeenCalled();
  });

  it("removes the space on a server without drafts when its session fails to start after its page left", async () => {
    vi.mocked(createSpace).mockResolvedValue(CREATED);
    let failStart: (error: Error) => void = () => {};
    sessionStart.create.mockReturnValue(
      new Promise((_resolve, reject) => {
        failStart = reject;
      }),
    );
    const view = renderWithSpaces(<SpaceStartDialog open onOpenChange={vi.fn()} />, {
      path: "/space",
      info: { ...SPACES_INFO, space_drafts: false },
    });
    const dialog = screen.getByRole("dialog", { name: "New space" });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "A reading list" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));
    await waitFor(() => expect(sessionStart.create).toHaveBeenCalled());
    view.rerender(<SpaceStartDialog open={false} onOpenChange={vi.fn()} />);
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();

    await act(async () => {
      failStart(new Error("The host went offline."));
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });

    // Only while nothing was built from it, checked on the server.
    await waitFor(() => expect(discardUnbuiltSpace).toHaveBeenCalledWith("new-1"));
    expect(deleteSpace).not.toHaveBeenCalled();
    expect(location().pathname).toBe("/space");
  });

  it.each([
    { drafts: true, outcome: "keeps it as the viewer's draft" },
    { drafts: false, outcome: "removes it on a server without drafts" },
  ])(
    "$outcome when New space is closed after a Build whose session failed to start",
    async ({ drafts }) => {
      vi.mocked(createSpace).mockResolvedValue(CREATED);
      sessionStart.create.mockRejectedValue(new Error("The host went offline."));
      const view = renderWithSpaces(<SpaceStartDialog open onOpenChange={vi.fn()} />, {
        path: "/space",
        info: { ...SPACES_INFO, space_drafts: drafts },
      });
      const invalidate = vi.spyOn(view.queryClient, "invalidateQueries");
      const dialog = screen.getByRole("dialog", { name: "New space" });
      fireEvent.change(within(dialog).getByRole("textbox", { name: "Describe the space" }), {
        target: { value: "A reading list" },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));
      await within(dialog).findByRole("alert");

      view.rerender(<SpaceStartDialog open={false} onOpenChange={vi.fn()} />);

      // Either way the list is read again: it shows the draft, or no longer shows the space.
      await waitFor(() => expect(invalidate).toHaveBeenCalled());
      if (drafts) expect(discardUnbuiltSpace).not.toHaveBeenCalled();
      else expect(discardUnbuiltSpace).toHaveBeenCalledWith("new-1");
      expect(deleteSpace).not.toHaveBeenCalled();
    },
  );

  async function startBlankThenLeave(info: typeof SPACES_INFO) {
    // The page-level hook reads the New session URL the blank space opened, as the app does.
    vi.mocked(createSpace).mockResolvedValue(CREATED);
    vi.mocked(getSpace).mockResolvedValue(CREATED);
    vi.mocked(getSpaceSession).mockResolvedValue(null);
    function LeaveNewSession() {
      useAdoptStartedSpaceSession();
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate("/tasks")}>
          Elsewhere
        </button>
      );
    }
    renderWithSpaces(
      <>
        <SpaceStartDialog open onOpenChange={vi.fn()} />
        <LeaveNewSession />
      </>,
      { path: "/space", info },
    );
    const dialog = screen.getByRole("dialog", { name: "New space" });
    // A blank space is described in New session, where its build message waits to be sent.
    fireEvent.click(within(dialog).getByRole("button", { name: "Blank" }));
    await waitFor(() => expect(location().searchParams.get(SPACE_START_PARAM)).toBe("new-1"));

    // The open dialog hides the rest of the page from the accessibility tree.
    fireEvent.click(screen.getByText("Elsewhere"));
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 10);
      });
    });
    expect(location().pathname).toBe("/tasks");
  }

  it("keeps a blank space when New session is left before the message is sent", async () => {
    await startBlankThenLeave(SPACES_INFO);
    // Left unsent, the space stays as the viewer's draft: nothing discards or deletes it.
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
    expect(deleteSpace).not.toHaveBeenCalled();
  });

  it("removes a blank space on a server without drafts when New session is left", async () => {
    // Such a server can't keep the unsent build, so the space is removed as it always was.
    await startBlankThenLeave({ ...SPACES_INFO, space_drafts: false });
    await waitFor(() => expect(discardUnbuiltSpace).toHaveBeenCalledWith("new-1"));
  });

  it("refreshes the list only after a space whose create finished after Cancel is deleted", async () => {
    let finishCreate: (space: Space) => void = () => {};
    vi.mocked(createSpace).mockReturnValue(
      new Promise<Space>((resolve) => {
        finishCreate = resolve;
      }),
    );
    let finishDelete: () => void = () => {};
    vi.mocked(discardUnbuiltSpace).mockReturnValue(
      new Promise((resolve) => {
        finishDelete = () => resolve(true);
      }),
    );
    const { queryClient } = renderWithSpaces(<SpaceStartDialog open onOpenChange={vi.fn()} />, {
      path: "/space",
    });
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const dialog = screen.getByRole("dialog", { name: "New space" });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "A reading list" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));
    await waitFor(() => expect(createSpace).toHaveBeenCalled());
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    finishCreate(CREATED);
    await waitFor(() => expect(discardUnbuiltSpace).toHaveBeenCalledWith("new-1"));
    // The space is still there until its delete finishes, so the list must not refetch it yet.
    expect(invalidate).not.toHaveBeenCalled();
    finishDelete();
    await waitFor(() => expect(invalidate).toHaveBeenCalled());
    expect(location().pathname).toBe("/space");
  });

  it("keeps the description and explains a failed build", async () => {
    vi.mocked(createSpace).mockRejectedValue(new Error("Spaces are turned off."));
    renderWithSpaces(<SpaceStartDialog open onOpenChange={vi.fn()} />);

    const dialog = screen.getByRole("dialog", { name: "New space" });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "A reading list" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));

    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("Couldn’t start building the space");
    expect(alert).toHaveTextContent("Spaces are turned off.");
    expect(within(dialog).getByRole("textbox", { name: "Describe the space" })).toHaveValue(
      "A reading list",
    );
  });

  it("names the description's field and its section differently", () => {
    renderWithSpaces(<SpaceStartDialog open onOpenChange={vi.fn()} />);
    const dialog = screen.getByRole("dialog", { name: "New space" });
    expect(within(dialog).getByRole("textbox", { name: "Describe the space" })).toBeInTheDocument();
    expect(within(dialog).getByRole("region", { name: "New space" })).toBeInTheDocument();
    expect(within(dialog).queryByRole("region", { name: "Describe the space" })).toBeNull();
  });

  it("says what a space is first", () => {
    renderWithSpaces(<SpaceStartDialog open onOpenChange={vi.fn()} />);
    const dialog = screen.getByRole("dialog", { name: "New space" });
    expect(within(dialog).getByText(SPACE_INTRO)).toBeInTheDocument();
    expect(within(dialog).getByText(/Say what it shows/)).toBeInTheDocument();
  });

  it("previews a template, then creates, publishes and opens it in one step", async () => {
    const created = spaceFixture({ id: "where-1", name: "Where was I?", version: "v0" });
    vi.mocked(createSpace).mockResolvedValue(created);
    vi.mocked(createSpaceRevision).mockResolvedValue({ id: "rev-9" });
    vi.mocked(publishSpaceRevision).mockResolvedValue(created);
    renderWithSpaces(<SpaceStartPage />, { path: "/space/new" });

    fireEvent.click(screen.getByRole("button", { name: "Where was I?" }));
    const preview = await screen.findByRole("dialog", { name: "Where was I?" });
    expect(within(preview).getByTestId("space-frame")).toBeInTheDocument();
    fireEvent.click(within(preview).getByRole("button", { name: "Use template" }));

    await waitFor(() => expect(location().pathname).toBe("/space/where-1"));
    expect(screen.queryByRole("dialog", { name: "Name your space" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("location")).toHaveAttribute(
      "data-state",
      JSON.stringify({ inApp: true }),
    );
    expect(createSpace).toHaveBeenCalledWith("Where was I?", undefined, {
      source: "new_dialog_builtin_template",
      builtinTemplate: "where-was-i",
    });
    expect(createSpaceRevision).toHaveBeenCalledWith(
      "where-1",
      expect.objectContaining({ html: expect.any(String) }),
    );
    expect(publishSpaceRevision).toHaveBeenCalledWith("where-1", "rev-9", "v0");
  });

  it("tries a failed template create again from the step that failed", async () => {
    const created = spaceFixture({ id: "where-2", name: "Where was I?", version: "v0" });
    vi.mocked(createSpace).mockResolvedValue(created);
    vi.mocked(createSpaceRevision)
      .mockRejectedValueOnce(new Error("Upload failed."))
      .mockResolvedValue({ id: "rev-2" });
    vi.mocked(publishSpaceRevision).mockResolvedValue(created);
    renderWithSpaces(<SpaceStartPage />, { path: "/space/new" });

    fireEvent.click(screen.getByRole("button", { name: "Where was I?" }));
    const preview = await screen.findByRole("dialog", { name: "Where was I?" });
    fireEvent.click(within(preview).getByRole("button", { name: "Use template" }));

    const alert = await within(preview).findByRole("alert");
    expect(alert).toHaveTextContent("Couldn’t create the space");
    expect(alert).toHaveTextContent("Upload failed.");
    fireEvent.click(within(preview).getByRole("button", { name: "Try again" }));

    await waitFor(() => expect(location().pathname).toBe("/space/where-2"));
    // The space from the first try is reused, not made twice.
    expect(createSpace).toHaveBeenCalledTimes(1);
    expect(publishSpaceRevision).toHaveBeenCalledWith("where-2", "rev-2", "v0");
  });

  it("publishes the uploaded revision again when only the publish failed", async () => {
    const created = spaceFixture({ id: "where-3", name: "Where was I?", version: "v0" });
    vi.mocked(createSpace).mockResolvedValue(created);
    vi.mocked(createSpaceRevision).mockResolvedValue({ id: "rev-3" });
    vi.mocked(publishSpaceRevision)
      .mockRejectedValueOnce(new Error("Publish failed."))
      .mockResolvedValue(created);
    renderWithSpaces(<SpaceStartPage />, { path: "/space/new" });

    fireEvent.click(screen.getByRole("button", { name: "Where was I?" }));
    const preview = await screen.findByRole("dialog", { name: "Where was I?" });
    fireEvent.click(within(preview).getByRole("button", { name: "Use template" }));
    expect(await within(preview).findByRole("alert")).toHaveTextContent("Publish failed.");
    fireEvent.click(within(preview).getByRole("button", { name: "Try again" }));

    await waitFor(() => expect(location().pathname).toBe("/space/where-3"));
    // Neither the space nor its revision is made twice.
    expect(createSpace).toHaveBeenCalledTimes(1);
    expect(createSpaceRevision).toHaveBeenCalledTimes(1);
    expect(publishSpaceRevision).toHaveBeenCalledTimes(2);
    expect(publishSpaceRevision).toHaveBeenLastCalledWith("where-3", "rev-3", "v0");
  });

  it("starts a blank space in New session with one click", async () => {
    vi.mocked(createSpace).mockResolvedValue(CREATED);
    renderWithSpaces(<SpaceStartPage />, { path: "/space/new" });

    const blank = screen.getByRole("button", { name: "Blank" });
    fireEvent.click(blank);
    // A second click while it is being made does not make another.
    fireEvent.click(blank);

    await waitFor(() => expect(location().searchParams.get(SPACE_START_PARAM)).toBe("new-1"));
    expect(createSpace).toHaveBeenCalledTimes(1);
    expect(createSpace).toHaveBeenCalledWith("Untitled space", undefined, {
      source: "new_dialog_builtin_template",
      builtinTemplate: "blank",
    });
    expect(createSpaceRevision).not.toHaveBeenCalled();
    // The build asks the session to name it.
    expect(location().searchParams.get("prompt")).toMatch(/give it a short name/);
  });

  it("shows a failed blank create under the templates, with Retry", async () => {
    vi.mocked(createSpace)
      .mockRejectedValueOnce(new Error("Spaces are turned off."))
      .mockResolvedValue(CREATED);
    renderWithSpaces(<SpaceStartPage />, { path: "/space/new" });

    fireEvent.click(screen.getByRole("button", { name: "Blank" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Spaces are turned off.");
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(location().searchParams.get(SPACE_START_PARAM)).toBe("new-1"));
  });
});
