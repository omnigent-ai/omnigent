import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import type { ServerInfo } from "@/lib/capabilities";
import { resetSpaceRailRequests, useSpaceRailRequest } from "@/lib/spaceRailTabs";
import {
  discardUnbuiltSpace,
  getSpace,
  getSpaceSession,
  recordSpaceActionDelivery,
} from "@/spaces/api/spaceApi";
import {
  acknowledgeStartedSpaceInput,
  adoptStartedSpaceSession,
  spaceSessionStarting,
} from "@/spaces/host/spaceSession";
import {
  noteSpaceStartFullScreen,
  rememberUnbuiltSpace,
  resetSpaceStarts,
  useAdoptStartedSpaceSession,
} from "./useAdoptStartedSpaceSession";
import {
  beginSessionCreation,
  noteSessionCreatedHere,
  noteFirstInputAccepted,
  noteSessionCreationFailed,
  resetSessionCreations,
} from "@/lib/sessionCreations";
import { SPACES_INFO, spaceFixture } from "./testUtils";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";
import type * as SpaceSessionModule from "@/spaces/host/spaceSession";

vi.mock("@/spaces/host/spaceSession", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceSessionModule>()),
  adoptStartedSpaceSession: vi.fn(async () => true),
  acknowledgeStartedSpaceInput: vi.fn(async (): Promise<string[]> => []),
}));
vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSpace: vi.fn(),
  getSpaceSession: vi.fn(),
  discardUnbuiltSpace: vi.fn(),
  recordSpaceActionDelivery: vi.fn(async () => undefined),
}));

// The create the Creating button began, which Created then finishes.
let pendingAttempt: number | null = null;

function finishCreate(sessionId: string, firstMessage: string): void {
  const attempt = pendingAttempt ?? beginSessionCreation();
  pendingAttempt = null;
  noteSessionCreatedHere(sessionId, firstMessage, attempt);
}

function Shell() {
  useAdoptStartedSpaceSession();
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <>
      <span aria-label="location">{location.pathname + location.search}</span>
      <button
        type="button"
        onClick={() => {
          finishCreate("conv_9", "Build");
          navigate("/c/conv_9?o=1&space_start=board");
        }}
      >
        Created, query kept
      </button>
      <button
        type="button"
        onClick={() => {
          // Build is sent: New session begins the create and shows the temporary session.
          pendingAttempt = beginSessionCreation();
          navigate("/c/temp:abc");
        }}
      >
        Creating
      </button>
      <button
        type="button"
        onClick={() => {
          // New session creates conv_9, then shows its page.
          finishCreate("conv_9", "Build");
          navigate("/c/conv_9");
        }}
      >
        Created
      </button>
      <button type="button" onClick={() => navigate("/tasks")}>
        Elsewhere
      </button>
      <button type="button" onClick={() => navigate("/c/conv_9")}>
        Session again
      </button>
      <button type="button" onClick={() => navigate("/c/conv_old")}>
        Existing session
      </button>
      <button type="button" onClick={() => navigate("/?prompt=Build&space_start=board")}>
        Back to New session
      </button>
    </>
  );
}

function renderShell(info: ServerInfo = SPACES_INFO) {
  // New session creates conv_9 in these tests; conv_old is a session the viewer already had.
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CapabilitiesProvider info={info}>
        <MemoryRouter initialEntries={["/?prompt=Build&space_start=board"]}>
          <Shell />
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  pendingAttempt = null;
  resetSpaceRailRequests();
  resetSpaceStarts();
  resetSessionCreations();
  vi.clearAllMocks();
});

describe("a session started beside a space", () => {
  it("shows the space's session as starting from its create until its requests are counted", async () => {
    renderShell();
    expect(spaceSessionStarting("board")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    // From Create session on, the space's own buttons wait instead of asking again.
    expect(spaceSessionStarting("board")).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    expect(spaceSessionStarting("board")).toBe(true);
    noteFirstInputAccepted("conv_9", "Build");
    await waitFor(() => expect(spaceSessionStarting("board")).toBe(false));
  });

  it("stops showing the space's session as starting when its create fails", () => {
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    expect(spaceSessionStarting("board")).toBe(true);
    noteSessionCreationFailed(pendingAttempt!);
    expect(spaceSessionStarting("board")).toBe(false);
  });

  it("stops showing the space's session as starting when linking it fails", async () => {
    vi.mocked(adoptStartedSpaceSession).mockRejectedValueOnce(new Error("offline"));
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    await waitFor(() => expect(spaceSessionStarting("board")).toBe(false));
  });

  it("shows the space in the session once it has its real ID", async () => {
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    expect(adoptStartedSpaceSession).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    expect(adoptStartedSpaceSession).toHaveBeenCalledWith("board", "conv_9");
    await waitFor(() =>
      expect(useSpaceRailRequest.getState().requested).toMatchObject({
        conversationId: "conv_9",
        key: "space:board",
      }),
    );
  });

  it("counts the space's requests delivered only once the session's first message is accepted", async () => {
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    expect(adoptStartedSpaceSession).toHaveBeenCalledWith("board", "conv_9");
    // Created, but its first message is still on its way, was refused or was cancelled:
    // nothing it carried counts as delivered, and Address all's comments stay open.
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(acknowledgeStartedSpaceInput).not.toHaveBeenCalled();

    noteFirstInputAccepted("conv_9", "Build");
    await waitFor(() =>
      expect(acknowledgeStartedSpaceInput).toHaveBeenCalledWith("board", "conv_9", "Build"),
    );
    noteFirstInputAccepted("conv_9", "Build");
    expect(acknowledgeStartedSpaceInput).toHaveBeenCalledTimes(1);
  });

  it("counts requests delivered by the message the server accepted, not the one created with", async () => {
    // The first send failed; the viewer removed the requests and sent something else.
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    noteFirstInputAccepted("conv_9", "Something else");
    await waitFor(() =>
      expect(acknowledgeStartedSpaceInput).toHaveBeenCalledWith(
        "board",
        "conv_9",
        "Something else",
      ),
    );
  });

  it("waits for the space's link before counting anything delivered", async () => {
    // The server takes deliveries only for the space's session, so an accepted first message
    // waits for the link to finish.
    let link: (() => void) | null = null;
    vi.mocked(adoptStartedSpaceSession).mockImplementationOnce(
      () =>
        new Promise<boolean>((resolve) => {
          link = () => resolve(true);
        }),
    );
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    noteFirstInputAccepted("conv_9", "Build");
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(acknowledgeStartedSpaceInput).not.toHaveBeenCalled();
    expect(link).not.toBeNull();
    link!();
    await waitFor(() =>
      expect(acknowledgeStartedSpaceInput).toHaveBeenCalledWith("board", "conv_9", "Build"),
    );
  });

  it("counts the requests delivered once a link that failed succeeds on the next visit", async () => {
    vi.mocked(adoptStartedSpaceSession).mockRejectedValueOnce(new Error("offline"));
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    noteFirstInputAccepted("conv_9", "Build");
    await waitFor(() => expect(adoptStartedSpaceSession).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(acknowledgeStartedSpaceInput).not.toHaveBeenCalled();

    // The viewer comes back to the session: the link is tried again, and the accepted first
    // message counts once it succeeds.
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    fireEvent.click(screen.getByRole("button", { name: "Session again" }));
    await waitFor(() => expect(adoptStartedSpaceSession).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(acknowledgeStartedSpaceInput).toHaveBeenCalledWith("board", "conv_9", "Build"),
    );
    expect(acknowledgeStartedSpaceInput).toHaveBeenCalledTimes(1);
  });

  it("tries again to record deliveries that failed when the session shows again", async () => {
    vi.mocked(acknowledgeStartedSpaceInput).mockResolvedValueOnce(["act1"]);
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    noteFirstInputAccepted("conv_9", "Build");
    await waitFor(() => expect(acknowledgeStartedSpaceInput).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(recordSpaceActionDelivery).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    fireEvent.click(screen.getByRole("button", { name: "Session again" }));
    await waitFor(() =>
      expect(recordSpaceActionDelivery).toHaveBeenCalledWith("board", "act1", "conv_9"),
    );
  });

  it("keeps a space full screen in the session started beside it in full screen", async () => {
    renderShell();
    noteSpaceStartFullScreen("board", true);

    fireEvent.click(screen.getByRole("button", { name: "Created" }));

    await waitFor(() =>
      expect(useSpaceRailRequest.getState().requested).toEqual({
        conversationId: "conv_9",
        key: "space:board",
        maximize: true,
        keepSidebar: true,
      }),
    );
  });

  it("docks a space that was docked beside New session", async () => {
    renderShell();
    noteSpaceStartFullScreen("board", true);
    noteSpaceStartFullScreen("board", false);

    fireEvent.click(screen.getByRole("button", { name: "Created" }));

    await waitFor(() =>
      expect(useSpaceRailRequest.getState().requested).toMatchObject({
        conversationId: "conv_9",
        maximize: false,
      }),
    );
  });

  it("adopts the space once when the host keeps the query on the session's page", async () => {
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Created, query kept" }));

    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_9?o=1"),
    );
    expect(screen.getByLabelText("location").textContent).toBe("/c/conv_9?o=1");
    expect(adoptStartedSpaceSession).toHaveBeenCalledTimes(1);
    expect(adoptStartedSpaceSession).toHaveBeenCalledWith("board", "conv_9");
  });

  it("forgets the space when New session is left without starting it", () => {
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    expect(adoptStartedSpaceSession).not.toHaveBeenCalled();
  });

  it("doesn't take an existing session the viewer opens instead for the space's", async () => {
    vi.mocked(getSpace).mockResolvedValue(spaceFixture({ id: "board", published_revision: null }));
    vi.mocked(getSpaceSession).mockResolvedValue(null);
    vi.mocked(discardUnbuiltSpace).mockResolvedValue({ restorableUntil: null });
    rememberUnbuiltSpace("board");
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Existing session" }));
    // Not linked, its requests not acknowledged, and Build's unbuilt space goes as if New
    // session were left.
    expect(adoptStartedSpaceSession).not.toHaveBeenCalled();
    await waitFor(() => expect(discardUnbuiltSpace).toHaveBeenCalledWith("board"));
    // A session created later from a plain New session isn't the space's either.
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    expect(adoptStartedSpaceSession).not.toHaveBeenCalled();
  });

  it("doesn't take a session this tab created before the space's New session opened", async () => {
    vi.mocked(getSpace).mockResolvedValue(spaceFixture({ id: "board", published_revision: null }));
    vi.mocked(getSpaceSession).mockResolvedValue(null);
    vi.mocked(discardUnbuiltSpace).mockResolvedValue({ restorableUntil: null });
    noteSessionCreatedHere("conv_old", "Earlier work");
    rememberUnbuiltSpace("board");
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Existing session" }));
    expect(adoptStartedSpaceSession).not.toHaveBeenCalled();
    await waitFor(() => expect(discardUnbuiltSpace).toHaveBeenCalledWith("board"));
  });

  it("keeps and links the space when Build was sent and the viewer left before the session existed", async () => {
    rememberUnbuiltSpace("board");
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    await Promise.resolve();
    expect(getSpace).not.toHaveBeenCalled();
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();

    // The create finishes while the viewer is on another page.
    finishCreate("conv_9", "Build");
    expect(adoptStartedSpaceSession).toHaveBeenCalledWith("board", "conv_9");
    await waitFor(() =>
      expect(useSpaceRailRequest.getState().requested).toMatchObject({
        conversationId: "conv_9",
        key: "space:board",
      }),
    );
  });

  it("doesn't take a session another create makes after the space's create failed", async () => {
    vi.mocked(getSpace).mockResolvedValue(spaceFixture({ id: "board", published_revision: null }));
    vi.mocked(getSpaceSession).mockResolvedValue(null);
    vi.mocked(discardUnbuiltSpace).mockResolvedValue({ restorableUntil: null });
    rememberUnbuiltSpace("board");
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    // The create fails (a runner that didn't launch, say): the draft goes back to the viewer.
    noteSessionCreationFailed(pendingAttempt!);
    pendingAttempt = null;
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    // A plain session the viewer creates later is not the space's, and Build's space goes.
    noteSessionCreatedHere("conv_plain", "Other work", beginSessionCreation());
    expect(adoptStartedSpaceSession).not.toHaveBeenCalled();
    await waitFor(() => expect(discardUnbuiltSpace).toHaveBeenCalledWith("board"));
  });

  it("never deletes an existing space whose Create session failed", async () => {
    // An unpublished space the viewer already had, with no session: it was never made to be
    // built here, so a failed create mustn't mark it for deletion.
    vi.mocked(getSpace).mockResolvedValue(spaceFixture({ id: "board", published_revision: null }));
    vi.mocked(getSpaceSession).mockResolvedValue(null);
    vi.mocked(discardUnbuiltSpace).mockResolvedValue({ restorableUntil: null });
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    noteSessionCreationFailed(pendingAttempt!);
    pendingAttempt = null;
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    await Promise.resolve();
    await Promise.resolve();
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
  });

  it("links the session its own create makes, when another create finishes first", () => {
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    const spaces = pendingAttempt!;
    pendingAttempt = null;
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    const other = beginSessionCreation();
    noteSessionCreatedHere("conv_other", "Other work", other);
    expect(adoptStartedSpaceSession).not.toHaveBeenCalled();
    noteSessionCreatedHere("conv_9", "Build", spaces);
    expect(adoptStartedSpaceSession).toHaveBeenCalledTimes(1);
    expect(adoptStartedSpaceSession).toHaveBeenCalledWith("board", "conv_9");
  });

  it("links the space again when its session shows after a link that failed", async () => {
    vi.mocked(adoptStartedSpaceSession).mockRejectedValueOnce(new Error("offline"));
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    expect(adoptStartedSpaceSession).toHaveBeenCalledTimes(1);
    await Promise.resolve();
    await Promise.resolve();
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    fireEvent.click(screen.getByRole("button", { name: "Created, query kept" }));
    await waitFor(() => expect(adoptStartedSpaceSession).toHaveBeenCalledTimes(2));
    expect(adoptStartedSpaceSession).toHaveBeenLastCalledWith("board", "conv_9");
  });

  it("deletes a space Build made when New session is left without sending it", async () => {
    vi.mocked(getSpace).mockResolvedValue(spaceFixture({ id: "board", published_revision: null }));
    vi.mocked(getSpaceSession).mockResolvedValue(null);
    vi.mocked(discardUnbuiltSpace).mockResolvedValue({ restorableUntil: null });
    rememberUnbuiltSpace("board");
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    await waitFor(() => expect(discardUnbuiltSpace).toHaveBeenCalledWith("board"));
  });

  it("keeps the space when the viewer returns and sends Build while the discard is waiting", async () => {
    vi.mocked(getSpace).mockResolvedValue(spaceFixture({ id: "board", published_revision: null }));
    let answerSessionLookup: (session: string | null) => void = () => {};
    vi.mocked(getSpaceSession).mockReturnValue(
      new Promise<string | null>((resolve) => {
        answerSessionLookup = resolve;
      }),
    );
    vi.mocked(discardUnbuiltSpace).mockResolvedValue({ restorableUntil: null });
    rememberUnbuiltSpace("board");
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    await waitFor(() => expect(getSpaceSession).toHaveBeenCalledWith("board"));
    fireEvent.click(screen.getByRole("button", { name: "Back to New session" }));
    fireEvent.click(screen.getByRole("button", { name: "Creating" }));
    // The lookup made before the viewer came back answers "no session" late.
    answerSessionLookup(null);
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Created" }));
    await waitFor(() => expect(adoptStartedSpaceSession).toHaveBeenCalled());
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
  });

  it("keeps a space that has a version or a session, or that a session started from", async () => {
    vi.mocked(getSpace).mockResolvedValue(spaceFixture({ id: "board" }));
    rememberUnbuiltSpace("board");
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    await waitFor(() => expect(getSpace).toHaveBeenCalledWith("board"));
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();

    // Unpublished, but it already has a space session.
    resetSpaceStarts();
    vi.mocked(getSpace).mockResolvedValue(spaceFixture({ id: "board", published_revision: null }));
    vi.mocked(getSpaceSession).mockResolvedValue("conv_7");
    rememberUnbuiltSpace("board");
    renderShell();
    fireEvent.click(screen.getAllByRole("button", { name: "Elsewhere" }).at(-1)!);
    await waitFor(() => expect(getSpaceSession).toHaveBeenCalledWith("board"));
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();

    resetSpaceStarts();
    rememberUnbuiltSpace("board");
    renderShell();
    fireEvent.click(screen.getAllByRole("button", { name: "Created" }).at(-1)!);
    await waitFor(() => expect(adoptStartedSpaceSession).toHaveBeenCalled());
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
  });
});

describe("with spaces off", () => {
  it("leaves a space_start URL alone and asks for no space", () => {
    renderShell({ ...SERVER_INFO_OFFLINE_FALLBACK, features: { spaces: false } });
    fireEvent.click(screen.getByRole("button", { name: "Created, query kept" }));
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/conv_9?o=1&space_start=board");
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    expect(adoptStartedSpaceSession).not.toHaveBeenCalled();
    expect(getSpace).not.toHaveBeenCalled();
    expect(getSpaceSession).not.toHaveBeenCalled();
    expect(discardUnbuiltSpace).not.toHaveBeenCalled();
  });
});
