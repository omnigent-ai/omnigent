import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { type OmnigentAnalyticsEvent, setOmnigentHostConfig } from "@/lib/host";
import { useNavigate } from "@/lib/routing";
import {
  type Space,
  createSpace,
  createSpaceRevision,
  deleteSpace,
  discardUnbuiltSpace,
  getSpace,
  getSpaceSession,
  publishSpaceRevision,
} from "@/spaces/api/spaceApi";
import { SPACE_START_PARAM } from "@/spaces/host/spacePages";
import { SPACE_INTRO, SpaceStartDialog, SpaceStartPage } from "./SpaceStart";
import { SPACES_INFO, renderWithSpaces, spaceFixture } from "./testUtils";
import { useAdoptStartedSpaceSession } from "./useAdoptStartedSpaceSession";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  createSpace: vi.fn(),
  deleteSpace: vi.fn(),
  getSpace: vi.fn(),
  getSpaceSession: vi.fn(),
  discardUnbuiltSpace: vi.fn(),
  createSpaceRevision: vi.fn(),
  publishSpaceRevision: vi.fn(),
}));
vi.mock("@/spaces/host/SpaceFrame", () => ({
  SpaceFrame: () => <div data-testid="space-frame" />,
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

afterEach(() => vi.clearAllMocks());

describe("New space", () => {
  it("builds the description into New session, with the space beside it", async () => {
    vi.mocked(createSpace).mockResolvedValue(CREATED);
    const onOpenChange = vi.fn();
    renderWithSpaces(<SpaceStartDialog open onOpenChange={onOpenChange} />, {
      path: "/space",
    });

    const dialog = screen.getByRole("dialog", { name: "New space" });
    const build = within(dialog).getByRole("button", { name: "Build" });
    expect(build).toBeDisabled();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "An incident tracker for my team" }),
    );
    const description = within(dialog).getByRole("textbox", { name: "Describe the space" });
    expect(description).toHaveValue("An incident tracker for my team");
    fireEvent.keyDown(description, { key: "Enter", ctrlKey: true });

    // The dialog reports its close before the router renders the new location, so wait on that.
    await waitFor(() => expect(location().pathname).toBe("/"));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(createSpace).toHaveBeenCalledWith(
      "An incident tracker for my team",
      "An incident tracker for my team",
    );
    const opened = location();
    expect(opened.searchParams.get(SPACE_START_PARAM)).toBe("new-1");
    // The session is not started here: the build instructions wait in the composer.
    expect(opened.searchParams.get("prompt")).toMatch(/space_id new-1/);
    expect(opened.searchParams.get("prompt")).toMatch(/An incident tracker for my team$/);
  });

  async function buildThenLeave(info: typeof SPACES_INFO) {
    // The page-level hook reads the New session URL the Build opened, as the app does.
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
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Describe the space" }), {
      target: { value: "An incident tracker for my team" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));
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

  it("keeps the space a Build made when New session is left before the message is sent", async () => {
    await buildThenLeave(SPACES_INFO);
    // Left unsent, the space stays as the viewer's draft: nothing discards or deletes it.
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
    expect(deleteSpace).not.toHaveBeenCalled();
  });

  it("removes the space a Build made on a server without drafts when New session is left", async () => {
    // Such a server can't keep the unsent build, so the space is removed as it always was.
    await buildThenLeave({ ...SPACES_INFO, space_drafts: false });
    await waitFor(() => expect(discardUnbuiltSpace).toHaveBeenCalledWith("new-1"));
  });

  it.each([
    ["is deleted", () => vi.mocked(deleteSpace).mockResolvedValue(undefined), true],
    [
      "cannot be deleted",
      () => vi.mocked(deleteSpace).mockRejectedValue(new Error("Failed")),
      false,
    ],
  ])(
    "reports a cancelled build failed only once its draft %s, though its create was pending",
    async (_label, setDelete, failed) => {
      const events: OmnigentAnalyticsEvent[] = [];
      setOmnigentHostConfig({ analytics: (event) => events.push(event) });
      try {
        let finishCreate: (space: Space) => void = () => {};
        vi.mocked(createSpace).mockReturnValue(
          new Promise<Space>((resolve) => {
            finishCreate = resolve;
          }),
        );
        setDelete();
        renderWithSpaces(<SpaceStartDialog open onOpenChange={vi.fn()} />, { path: "/space" });
        const dialog = screen.getByRole("dialog", { name: "New space" });
        fireEvent.change(within(dialog).getByRole("textbox", { name: "Describe the space" }), {
          target: { value: "A reading list" },
        });
        fireEvent.click(within(dialog).getByRole("button", { name: "Build" }));
        await waitFor(() => expect(createSpace).toHaveBeenCalled());
        fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
        finishCreate(CREATED);
        await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith("new-1"));
        await act(async () => {});

        const buildPhases = events
          .filter(
            (event) =>
              event.type === "interaction_phase" && event.interactionKind === "build_space",
          )
          .map((event) => (event.type === "interaction_phase" ? event.phase : ""));
        expect(buildPhases).toEqual(failed ? ["start", "complete"] : ["start"]);
      } finally {
        setOmnigentHostConfig({});
      }
    },
  );

  it("refreshes the list only after a space whose create finished after Cancel is deleted", async () => {
    let finishCreate: (space: Space) => void = () => {};
    vi.mocked(createSpace).mockReturnValue(
      new Promise<Space>((resolve) => {
        finishCreate = resolve;
      }),
    );
    let finishDelete: () => void = () => {};
    vi.mocked(deleteSpace).mockReturnValue(
      new Promise((resolve) => {
        finishDelete = () => resolve(undefined);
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
    await waitFor(() => expect(deleteSpace).toHaveBeenCalledWith("new-1"));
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
    expect(alert).toHaveTextContent("Couldn’t create the space");
    expect(alert).toHaveTextContent("Spaces are turned off.");
    expect(within(dialog).getByRole("textbox", { name: "Describe the space" })).toHaveValue(
      "A reading list",
    );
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
      JSON.stringify({ keepSidebar: true, entry: "new" }),
    );
    expect(createSpace).toHaveBeenCalledWith("Where was I?");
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
    expect(createSpace).toHaveBeenCalledWith("Untitled space");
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
