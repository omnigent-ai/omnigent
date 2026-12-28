import { useEffect } from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  type Space,
  createSpaceComment,
  getSpace,
  getSpaceContent,
  getSpaceSessionStatus,
  listSpaceComments,
} from "@/spaces/api/spaceApi";
import {
  beginSpaceOpening,
  resetSpaceRailRequests,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { SpaceFrameCacheHost } from "@/spaces/host/CachedSpaceFrame";
import type { SpaceFrameProps } from "@/spaces/host/SpaceFrame";
import { cachedSpaceFrames, resetSpaceFrameCache } from "@/spaces/host/spaceFrameCache";
import { installMoveBefore } from "@/spaces/host/spaceFrameCacheTestUtils";
import { SPACE_SDK_VERSION } from "@/spaces/sdk/spaceProtocol";
import { SpaceView } from "./SpaceView";
import { renderWithSpaces, spaceFixture } from "./testUtils";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSpace: vi.fn(),
  getSpaceContent: vi.fn(),
  getSpaceSessionStatus: vi.fn(),
  listSpaceComments: vi.fn(),
  createSpaceComment: vi.fn(),
}));
let frameProps: SpaceFrameProps | null = null;
vi.mock("@/spaces/host/SpaceFrame", () => ({
  SpaceFrame: (props: SpaceFrameProps) => {
    frameProps = props;
    // Its page connects as it mounts, from when the frame cache keeps it.
    const { onStarted } = props;
    useEffect(() => onStarted?.(), [onStarted]);
    return (
      <div data-testid="space-frame">
        {props.content.html}
        <input aria-label="Frame input" />
      </div>
    );
  },
}));

const BOARD = spaceFixture({ id: "board" });

/** Focus moves into the frame, as a click in the sandboxed frame does; the host sees the blur. */
async function useFrame(): Promise<HTMLElement> {
  const input = screen.getByLabelText("Frame input");
  input.focus();
  await act(async () => {
    window.dispatchEvent(new Event("blur"));
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 0);
    });
  });
  return input;
}

function renderView(space = BOARD, onReloadSpace = vi.fn()) {
  renderWithSpaces(
    <SpaceView
      space={space}
      sessionId="conv_1"
      onReloadSpace={onReloadSpace}
      toolbarTarget={null}
      renderToolbar={(commentsButton) => commentsButton}
    />,
  );
  return onReloadSpace;
}

beforeEach(() => {
  frameProps = null;
  vi.mocked(getSpaceContent).mockResolvedValue({
    revision_id: "rev-1",
    html: "<p>board</p>",
    sdk_version: SPACE_SDK_VERSION,
    capabilities: ["data.read"],
  });
  vi.mocked(listSpaceComments).mockResolvedValue({ items: [], canComment: true });
});
afterEach(() => {
  vi.clearAllMocks();
  resetSpaceRailRequests();
});

describe("where a space came from", () => {
  it("names the template and its publisher above the space", () => {
    renderView({
      ...BOARD,
      origin: { template_id: "t1", template_name: "Course planner", publisher_name: "Ada" },
    });
    expect(screen.getByText(/Made from the template/)).toHaveTextContent(
      "Made from the template Course planner published by Ada.",
    );
  });

  it("says nothing for a space that was not made from one, or an older record", () => {
    renderView({ ...BOARD, origin: null });
    expect(screen.queryByText(/Made from the template/)).toBeNull();
    renderView({
      ...BOARD,
      origin: { template_id: "t1", template_name: null, publisher_name: null },
    });
    expect(screen.getByText(/Made from the template/)).toHaveTextContent(
      "Made from the template (unnamed).",
    );
  });
});

describe("a space whose frame is kept when the viewer leaves", () => {
  let uninstall: () => void;
  beforeEach(() => {
    uninstall = installMoveBefore();
  });
  afterEach(() => {
    resetSpaceFrameCache();
    uninstall();
  });

  // `place` names where the space shows: another name is another place for the same space, as
  // when a layout change moves it from one to the other.
  const page = (
    space: Space | null,
    onReload = vi.fn(),
    place = "panel",
    ticketsProject?: { id: string; name: string },
  ) => (
    <>
      <SpaceFrameCacheHost />
      {space && (
        <SpaceView
          key={place}
          space={space}
          sessionId="conv_1"
          onReloadSpace={onReload}
          toolbarTarget={null}
          renderToolbar={(commentsButton) => commentsButton}
          ticketsProject={ticketsProject}
          ticketsActive={ticketsProject !== undefined}
        />
      )}
    </>
  );

  it("does not show a frame kept from a project's Home anywhere else, where it could read tickets", async () => {
    const home = { id: "project-1", name: "Payments" };
    const { rerender } = renderWithSpaces(page(BOARD, vi.fn(), "panel", home));
    const inHome = await screen.findByLabelText("Frame input");

    // The same space opened on its own, then as another project's Home: a new page each time.
    rerender(page(null));
    rerender(page(BOARD));
    const standalone = await screen.findByLabelText("Frame input");
    expect(standalone).not.toBe(inHome);

    rerender(page(null));
    rerender(page(BOARD, vi.fn(), "panel", { id: "project-2", name: "Billing" }));
    const inOtherHome = await screen.findByLabelText("Frame input");
    expect(inOtherHome).not.toBe(inHome);
    expect(inOtherHome).not.toBe(standalone);
  });

  it("keeps a draft typed in a project's Home and one typed in the space on its own, each in its place", async () => {
    const home = { id: "project-1", name: "Payments" };
    const inHomePage = () => page(BOARD, vi.fn(), "panel", home);
    // The page on screen: a kept one waits in the cache's parking, outside any place.
    const shown = () => document.querySelector("[data-space-frame-slot] input");
    const { rerender } = renderWithSpaces(inHomePage());
    await screen.findByTestId("space-frame");
    const inHome = await useFrame();
    fireEvent.change(inHome, { target: { value: "home draft" } });

    rerender(page(null));
    rerender(page(BOARD));
    await waitFor(() => expect(shown()).not.toBeNull());
    expect(shown()).not.toBe(inHome);
    const standalone = shown() as HTMLInputElement;
    standalone.focus();
    await act(async () => {
      window.dispatchEvent(new Event("blur"));
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    fireEvent.change(standalone, { target: { value: "standalone draft" } });

    // Home again, then the space on its own again: each shows the page the viewer left there.
    rerender(page(null));
    rerender(inHomePage());
    await waitFor(() => expect(shown()).toBe(inHome));
    expect(inHome).toHaveValue("home draft");

    rerender(page(null));
    rerender(page(BOARD));
    await waitFor(() => expect(shown()).toBe(standalone));
    expect(standalone).toHaveValue("standalone draft");
  });

  it("still asks before a newer version replaces a page they used, left and came back to", async () => {
    const onReload = vi.fn();
    const { rerender } = renderWithSpaces(page(BOARD, onReload));
    await screen.findByTestId("space-frame");
    const input = await useFrame();
    fireEvent.change(input, { target: { value: "half written" } });

    // Away and back: the same page, with what they typed.
    rerender(page(null));
    rerender(page(BOARD, onReload));
    await waitFor(() =>
      expect(
        screen.getByLabelText("Frame input").closest("[data-space-frame-slot]"),
      ).not.toBeNull(),
    );
    expect(screen.getByLabelText("Frame input")).toBe(input);

    // A newer version is published before they touch the page again: it stays, with the notice.
    act(() => frameProps?.onRevisionChanged());
    rerender(page({ ...BOARD, published_revision: "rev-2" }, onReload));
    expect(onReload).not.toHaveBeenCalled();
    expect(screen.getByText(/New version available\./)).toBeVisible();
    expect(screen.getByLabelText("Frame input")).toBe(input);
    expect(input).toHaveValue("half written");
    expect(screen.getByTestId("space-frame")).toHaveTextContent("<p>board</p>");

    // Reload is the viewer's own choice to give the draft up for the newer version.
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalledTimes(1);
  });

  it("still asks when the page that used it is replaced by another in the same step", async () => {
    const onReload = vi.fn();
    const { rerender } = renderWithSpaces(page(BOARD, onReload));
    await screen.findByTestId("space-frame");
    const input = await useFrame();
    fireEvent.change(input, { target: { value: "half written" } });
    // The page learns of a newer version, which it is told only once.
    act(() => frameProps?.onRevisionChanged());

    // The new place renders before the old one lets the frame go.
    rerender(page(BOARD, onReload, "drawer"));
    await waitFor(() =>
      expect(
        screen.getByLabelText("Frame input").closest("[data-space-frame-slot]"),
      ).not.toBeNull(),
    );
    expect(screen.getByLabelText("Frame input")).toBe(input);
    // It took the page's notes with the frame: used, and with a newer version waiting.
    expect(screen.getByText(/New version available\./)).toBeVisible();

    rerender(page({ ...BOARD, published_revision: "rev-2" }, onReload, "drawer"));
    expect(onReload).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Frame input")).toBe(input);
    expect(input).toHaveValue("half written");
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalledTimes(1);
  });

  it("keeps a used page of the older revision when another place takes over with the newer one known", async () => {
    const onReload = vi.fn();
    const newer = { ...BOARD, published_revision: "rev-2" };
    const { rerender } = renderWithSpaces(page(BOARD, onReload));
    await screen.findByTestId("space-frame");
    const input = await useFrame();
    fireEvent.change(input, { target: { value: "half written" } });
    // The space now names a newer version, whose content the next read returns.
    vi.mocked(getSpaceContent).mockResolvedValue({
      revision_id: "rev-2",
      html: "<p>board, version two</p>",
      sdk_version: SPACE_SDK_VERSION,
      capabilities: ["data.read"],
    });
    rerender(page(newer, onReload));
    expect(screen.getByText(/New version available\./)).toBeVisible();

    // Another place takes the space over in the same step, knowing only the newer version.
    rerender(page(newer, onReload, "drawer"));
    await act(async () => {
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 20);
      });
    });

    // The page with the draft is the one on screen, with its notice, until Reload.
    expect(screen.getAllByLabelText("Frame input")).toHaveLength(1);
    expect(screen.getByLabelText("Frame input")).toBe(input);
    expect(input).toHaveValue("half written");
    expect(screen.getByTestId("space-frame")).toHaveTextContent("<p>board</p>");
    expect(screen.getByText(/New version available\./)).toBeVisible();
    expect(onReload).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(screen.getByTestId("space-frame")).toHaveTextContent("<p>board, version two</p>"),
    );
    expect(cachedSpaceFrames()).toHaveLength(1);
  });

  it.each([
    {
      change: "access",
      after: {
        ...BOARD,
        permissions: { ...BOARD.permissions, write_data: !BOARD.permissions.write_data },
      },
    },
    { change: "identity", after: { ...BOARD, viewer_id: "someone-else@example.com" } },
  ])(
    "starts the page again, not the kept one, when the viewer's $change changed meanwhile",
    async ({ after }) => {
      const { rerender } = renderWithSpaces(page(BOARD));
      await screen.findByTestId("space-frame");
      const input = await useFrame();

      rerender(page(null));
      expect(cachedSpaceFrames()).toHaveLength(1);
      rerender(page(after));

      await waitFor(() =>
        expect(
          screen.getByLabelText("Frame input").closest("[data-space-frame-slot]"),
        ).not.toBeNull(),
      );
      // A new page for who they are and what they may do now; the one kept before is gone.
      expect(screen.getAllByLabelText("Frame input")).toHaveLength(1);
      expect(screen.getByLabelText("Frame input")).not.toBe(input);
      expect(cachedSpaceFrames()).toHaveLength(1);
    },
  );
});

describe("a space beside a session", () => {
  it("closes its comments from their panel and hands focus back to the Comments button", async () => {
    renderView();
    const commentsButton = screen.getByRole("button", { name: "Comments" });
    fireEvent.click(commentsButton);
    expect(screen.getByText("No open comments.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Close comments" }));
    expect(screen.queryByText("No open comments.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Close comments" })).toBeNull();
    await waitFor(() => expect(commentsButton).toHaveFocus());
    expect(commentsButton).toHaveAttribute("aria-pressed", "false");
  });

  it("runs its published page, sending its work to the session beside it", async () => {
    renderView();
    expect(await screen.findByTestId("space-frame")).toHaveTextContent("<p>board</p>");
    expect(frameProps?.sessionId).toBe("conv_1");
    await waitFor(() => expect(frameProps?.onAddComment).toBeDefined());
  });

  it("loads the newer version as soon as the page learns one is published", async () => {
    const onReload = renderView();
    await screen.findByTestId("space-frame");
    act(() => frameProps?.onRevisionChanged());
    expect(onReload).toHaveBeenCalledTimes(1);
    expect(
      screen.getByText(/A newer version of this space was published\. Loading it…/),
    ).toBeVisible();
    // The button stays for a reload that did not bring the new version.
    fireEvent.click(screen.getByRole("button", { name: "Load new version" }));
    expect(onReload).toHaveBeenCalledTimes(2);
  });

  it("keeps a page the viewer has used on screen when a newer version is published", async () => {
    const onReload = vi.fn();
    const view = (space: Space) => (
      <SpaceView
        space={space}
        sessionId="conv_1"
        onReloadSpace={onReload}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />
    );
    const { rerender } = renderWithSpaces(view(BOARD));
    await screen.findByTestId("space-frame");
    await useFrame();
    act(() => frameProps?.onRevisionChanged());
    expect(onReload).not.toHaveBeenCalled();
    expect(screen.getByText(/New version available\./)).toBeVisible();

    // The space now names the newer version; the page keeps running the one on screen.
    vi.mocked(getSpaceContent).mockClear();
    rerender(view({ ...BOARD, published_revision: "rev-2" }));
    expect(getSpaceContent).not.toHaveBeenCalled();
    expect(screen.getByTestId("space-frame")).toHaveTextContent("<p>board</p>");

    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalledTimes(1);
  });

  it("keeps the page the viewer is using, with its notice, when a refresh of it fails", async () => {
    renderView();
    await screen.findByTestId("space-frame");
    let fail: (error: Error) => void = () => {};
    vi.mocked(getSpaceContent).mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        fail = reject;
      }),
    );
    act(() => frameProps?.onRevisionChanged());
    const input = await useFrame();
    await act(async () => {
      fail(new Error("upstream exploded"));
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 20);
      });
    });
    expect(screen.queryByText("Couldn’t load the space")).toBeNull();
    expect(screen.getByLabelText("Frame input")).toBe(input);
    expect(screen.getByText(/New version available\./)).toBeVisible();
  });

  it("shows the error and Retry when refreshing the page fails, though its old content is still there", async () => {
    renderView();
    await screen.findByTestId("space-frame");
    vi.mocked(getSpaceContent).mockRejectedValueOnce(new Error("upstream exploded"));
    act(() => frameProps?.onRevisionChanged());
    expect(await screen.findByText("Couldn’t load the space")).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByTestId("space-frame")).toHaveTextContent("<p>board</p>");
  });

  it("tells a used page about a newer version the space names, without any notice from the page", async () => {
    const onReload = vi.fn();
    const view = (space: Space) => (
      <SpaceView
        space={space}
        sessionId="conv_1"
        onReloadSpace={onReload}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />
    );
    const { rerender } = renderWithSpaces(view(BOARD));
    await screen.findByTestId("space-frame");
    await useFrame();
    rerender(view({ ...BOARD, published_revision: "rev-2" }));
    expect(screen.getByText(/New version available\./)).toBeVisible();
    expect(screen.getByTestId("space-frame")).toHaveTextContent("<p>board</p>");
  });

  it("keeps the version on screen when the viewer uses the page while a newer one loads", async () => {
    const view = (space: Space) => (
      <SpaceView
        space={space}
        sessionId="conv_1"
        onReloadSpace={vi.fn()}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />
    );
    const { rerender } = renderWithSpaces(view(BOARD));
    await screen.findByTestId("space-frame");
    let finish: (content: Awaited<ReturnType<typeof getSpaceContent>>) => void = () => {};
    vi.mocked(getSpaceContent).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    rerender(view({ ...BOARD, published_revision: "rev-2" }));
    // The viewer types into the old page while the new one is still loading.
    const input = await useFrame();
    expect(screen.getByTestId("space-frame")).toHaveTextContent("<p>board</p>");
    await act(async () => {
      finish({
        revision_id: "rev-2",
        html: "<p>new look</p>",
        sdk_version: SPACE_SDK_VERSION,
        capabilities: ["data.read"],
      });
    });
    // Query updates are delivered on a timer: let them run before the page is checked.
    await act(async () => {
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 20);
      });
    });
    expect(screen.getByTestId("space-frame")).toHaveTextContent("<p>board</p>");
    expect(screen.getByLabelText("Frame input")).toBe(input);
    expect(frameProps?.content.revision_id).toBe("rev-1");
  });

  it("keeps the content on screen when a refresh of the same version lands after the viewer used it", async () => {
    renderView();
    await screen.findByTestId("space-frame");
    let finish: (content: Awaited<ReturnType<typeof getSpaceContent>>) => void = () => {};
    vi.mocked(getSpaceContent).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    // A newer version is published, so the page refreshes the revision it shows.
    act(() => frameProps?.onRevisionChanged());
    const input = await useFrame();
    await act(async () => {
      finish({
        revision_id: "rev-2",
        html: "<p>new look</p>",
        sdk_version: SPACE_SDK_VERSION,
        capabilities: ["data.read"],
      });
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 20);
      });
    });
    expect(screen.getByTestId("space-frame")).toHaveTextContent("<p>board</p>");
    expect(screen.getByLabelText("Frame input")).toBe(input);
    expect(frameProps?.content.revision_id).toBe("rev-1");
    // The notice and its Reload stay, since the frame still shows the version it replaces.
    expect(screen.getByText(/New version available\./)).toBeVisible();
    expect(screen.getByRole("button", { name: "Reload" })).toBeVisible();
  });

  it("keeps the previous version running while a newly published one loads", async () => {
    const { rerender } = renderWithSpaces(
      <SpaceView
        space={BOARD}
        sessionId="conv_1"
        onReloadSpace={vi.fn()}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />,
    );
    expect(await screen.findByTestId("space-frame")).toHaveTextContent("<p>board</p>");
    let finish: (content: Awaited<ReturnType<typeof getSpaceContent>>) => void = () => {};
    vi.mocked(getSpaceContent).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    rerender(
      <SpaceView
        space={{ ...BOARD, published_revision: "rev-2" }}
        sessionId="conv_1"
        onReloadSpace={vi.fn()}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />,
    );
    // No "Loading space…" in between: the old page stays, with a quiet note.
    expect(screen.queryByText("Loading space…")).toBeNull();
    expect(screen.getByTestId("space-frame")).toHaveTextContent("<p>board</p>");
    expect(screen.getByText("Updating to the new version…")).toBeVisible();
    await act(async () => {
      finish({
        revision_id: "rev-2",
        html: "<p>new look</p>",
        sdk_version: SPACE_SDK_VERSION,
        capabilities: ["data.read"],
      });
    });
    await waitFor(() =>
      expect(screen.getByTestId("space-frame")).toHaveTextContent("<p>new look</p>"),
    );
    expect(screen.queryByText("Updating to the new version…")).toBeNull();
  });

  it("names the space while its page loads", () => {
    vi.mocked(getSpaceContent).mockReturnValueOnce(new Promise(() => {}));
    renderView();
    expect(screen.getByText(BOARD.name)).toBeVisible();
    expect(screen.getByText("Loading space…")).toBeVisible();
  });

  it("waits for another space's own page instead of showing the previous space's", async () => {
    const { rerender } = renderWithSpaces(
      <SpaceView
        space={BOARD}
        sessionId="conv_1"
        onReloadSpace={vi.fn()}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />,
    );
    await screen.findByTestId("space-frame");
    vi.mocked(getSpaceContent).mockReturnValueOnce(new Promise(() => {}));
    rerender(
      <SpaceView
        space={spaceFixture({ id: "other" })}
        sessionId="conv_1"
        onReloadSpace={vi.fn()}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />,
    );
    expect(screen.getByText("Loading space…")).toBeVisible();
    // The wait is announced to screen readers, not only drawn.
    expect(screen.getByText("Loading space…")).toHaveAttribute("role", "status");
    expect(screen.queryByTestId("space-frame")).toBeNull();
  });

  it("opens the comments beside it, starting from a selection", async () => {
    renderView();
    await waitFor(() => expect(frameProps?.onAddComment).toBeDefined());
    act(() =>
      frameProps?.onAddComment?.({
        text: "Ship it",
        occurrence: 1,
        rect: { x: 0, y: 0, width: 1, height: 1 },
      }),
    );
    expect(screen.getByRole("button", { name: "Comments" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByPlaceholderText("Add a comment…")).toBeInTheDocument();
  });

  it("keeps a comment whose save failed in the panel, with its selection, to try again", async () => {
    vi.mocked(createSpaceComment).mockRejectedValueOnce(new Error("The server is unreachable"));
    renderView();
    await waitFor(() => expect(frameProps?.onAddComment).toBeDefined());
    act(() =>
      frameProps?.onAddComment?.({
        text: "Ship it",
        occurrence: 1,
        rect: { x: 0, y: 0, width: 1, height: 1 },
      }),
    );
    const field = screen.getByPlaceholderText("Add a comment…");
    fireEvent.change(field, { target: { value: "Move it to Done" } });
    fireEvent.click(screen.getByRole("button", { name: "Add Comment" }));

    await waitFor(() => expect(createSpaceComment).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByText(/The server is unreachable/)).toBeInTheDocument());
    expect(screen.getByRole("alert")).toHaveTextContent("The server is unreachable");
    // The text and the selection it was on are still there.
    expect(screen.getByPlaceholderText("Add a comment…")).toHaveValue("Move it to Done");
    expect(screen.getByText("Ship it")).toBeInTheDocument();

    vi.mocked(createSpaceComment).mockResolvedValueOnce({
      id: "c1",
      body: "Move it to Done",
      status: "draft",
      anchor: { text: "Ship it", label: null, ref: null, occurrence: 1 },
      createdBy: BOARD.viewer_id,
      createdAt: 1,
      updatedAt: 1,
    });
    fireEvent.click(screen.getByRole("button", { name: "Add Comment" }));
    await waitFor(() => expect(createSpaceComment).toHaveBeenCalledTimes(2));
    const [first, retry] = vi.mocked(createSpaceComment).mock.calls;
    expect(retry).toEqual(first);
  });

  it.each([
    ["other text", "Launch date", 1],
    ["the same text elsewhere", "Ship it", 2],
  ])(
    "leaves a newer draft on %s alone when an earlier comment finishes saving",
    async (_case, nextText, nextOccurrence) => {
      let finish: (() => void) | undefined;
      vi.mocked(createSpaceComment).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = () =>
              resolve({
                id: "c1",
                body: "Move it to Done",
                status: "draft",
                anchor: { text: "Ship it", label: null, ref: null, occurrence: 1 },
                createdBy: BOARD.viewer_id,
                createdAt: 1,
                updatedAt: 1,
              });
          }),
      );
      renderView();
      await waitFor(() => expect(frameProps?.onAddComment).toBeDefined());
      const select = (text: string, occurrence = 1) =>
        act(() =>
          frameProps?.onAddComment?.({
            text,
            occurrence,
            rect: { x: 0, y: 0, width: 1, height: 1 },
          }),
        );
      select("Ship it");
      fireEvent.change(screen.getByPlaceholderText("Add a comment…"), {
        target: { value: "Move it to Done" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Add Comment" }));
      await waitFor(() => expect(createSpaceComment).toHaveBeenCalledTimes(1));

      // While it saves, the viewer selects other text and starts the next comment.
      select(nextText, nextOccurrence);
      fireEvent.change(screen.getByPlaceholderText("Add a comment…"), {
        target: { value: "Check this" },
      });
      await act(async () => finish?.());

      expect(screen.getByPlaceholderText("Add a comment…")).toHaveValue("Check this");
    },
  );

  it("keeps the draft read-only while its comment saves, so finishing can't erase newer text", async () => {
    let finish: ((saved: boolean) => void) | undefined;
    vi.mocked(createSpaceComment).mockImplementationOnce(
      () =>
        new Promise((resolve, reject) => {
          finish = (saved) =>
            saved
              ? resolve({
                  id: "c1",
                  body: "Move it to Done",
                  status: "draft",
                  anchor: { text: "Ship it", label: null, ref: null, occurrence: 1 },
                  createdBy: BOARD.viewer_id,
                  createdAt: 1,
                  updatedAt: 1,
                })
              : reject(new Error("offline"));
        }),
    );
    renderView();
    await waitFor(() => expect(frameProps?.onAddComment).toBeDefined());
    act(() =>
      frameProps?.onAddComment?.({
        text: "Ship it",
        occurrence: 1,
        rect: { x: 0, y: 0, width: 1, height: 1 },
      }),
    );
    const box = screen.getByPlaceholderText("Add a comment…");
    fireEvent.change(box, { target: { value: "Move it to Done" } });
    fireEvent.click(screen.getByRole("button", { name: "Add Comment" }));
    await waitFor(() => expect(createSpaceComment).toHaveBeenCalledTimes(1));

    // Same selection: the text can't change and a second Add can't be sent while it saves.
    expect(box).toHaveAttribute("readonly");
    expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
    fireEvent.keyDown(box, { key: "Enter" });
    expect(createSpaceComment).toHaveBeenCalledTimes(1);

    await act(async () => finish?.(false));
    // A failed save gives the text back to edit.
    expect(box).not.toHaveAttribute("readonly");
    expect(box).toHaveValue("Move it to Done");
  });

  it("loads the page again with what the viewer may do after their access changes", async () => {
    const reader = spaceFixture({
      id: "board",
      permissions: { read: true, write_data: false, publish: false, manage: false },
    });
    vi.mocked(getSpaceContent)
      .mockResolvedValueOnce({
        revision_id: "rev-1",
        html: "<p>board</p>",
        sdk_version: SPACE_SDK_VERSION,
        capabilities: ["data.read"],
      })
      .mockResolvedValueOnce({
        revision_id: "rev-1",
        html: "<p>board</p>",
        sdk_version: SPACE_SDK_VERSION,
        capabilities: ["data.read", "data.write"],
      });
    const view = renderWithSpaces(
      <SpaceView
        space={reader}
        sessionId="conv_1"
        onReloadSpace={vi.fn()}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />,
    );
    await waitFor(() => expect(frameProps?.content.capabilities).toEqual(["data.read"]));
    // The viewer uses the page first, which must not keep the capabilities they had before.
    await useFrame();

    view.rerender(
      <SpaceView
        space={{ ...reader, permissions: { ...reader.permissions, write_data: true } }}
        sessionId="conv_1"
        onReloadSpace={vi.fn()}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />,
    );
    await waitFor(() =>
      expect(frameProps?.content.capabilities).toEqual(["data.read", "data.write"]),
    );
    expect(getSpaceContent).toHaveBeenCalledTimes(2);
  });

  it("replaces a used page, and its input, when write access is revoked", async () => {
    const writer = spaceFixture({
      id: "board",
      permissions: { read: true, write_data: true, publish: false, manage: false },
    });
    vi.mocked(getSpaceContent)
      .mockResolvedValueOnce({
        revision_id: "rev-1",
        html: "<p>board</p>",
        sdk_version: SPACE_SDK_VERSION,
        capabilities: ["data.read", "data.write"],
      })
      .mockResolvedValueOnce({
        revision_id: "rev-1",
        html: "<p>board</p>",
        sdk_version: SPACE_SDK_VERSION,
        capabilities: ["data.read"],
      });
    const view = renderWithSpaces(
      <SpaceView
        space={writer}
        sessionId="conv_1"
        onReloadSpace={vi.fn()}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />,
    );
    await waitFor(() =>
      expect(frameProps?.content.capabilities).toEqual(["data.read", "data.write"]),
    );
    const input = await useFrame();

    view.rerender(
      <SpaceView
        space={{ ...writer, permissions: { ...writer.permissions, write_data: false } }}
        sessionId="conv_1"
        onReloadSpace={vi.fn()}
        toolbarTarget={null}
        renderToolbar={(commentsButton) => commentsButton}
      />,
    );
    await waitFor(() => expect(frameProps?.content.capabilities).toEqual(["data.read"]));
    expect(screen.getByLabelText("Frame input")).not.toBe(input);
  });

  it("releases an opening screen when the page can't load, so its notice shows", async () => {
    beginSpaceOpening("board", "Launch board");
    vi.mocked(getSpaceContent).mockRejectedValue(new Error("upstream exploded"));
    renderView();
    expect(await screen.findByText("Couldn’t load the space")).toBeVisible();
    expect(useSpaceRailRequest.getState().opening).toBeNull();
  });

  it("explains a page written for a newer SDK, and releases an opening screen so it shows", async () => {
    beginSpaceOpening("board", "Launch board");
    vi.mocked(getSpaceContent).mockResolvedValue({
      revision_id: "rev-1",
      html: "",
      sdk_version: SPACE_SDK_VERSION + 1,
      capabilities: [],
    });
    renderView();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This space needs a newer version of Omnigent",
    );
    expect(screen.queryByTestId("space-frame")).toBeNull();
    expect(useSpaceRailRequest.getState().opening).toBeNull();
  });
});

describe("a space with nothing published", () => {
  const draft = spaceFixture({ id: "draft", published_revision: null });

  it.each([
    ["running", 3_000],
    ["idle", 10_000],
  ] as const)("pauses both build polls while hidden (session: %s)", async (status, interval) => {
    vi.mocked(getSpaceSessionStatus).mockResolvedValue({ sessionId: "conv_1", status });
    const published = { ...draft, published_revision: "rev-2" };
    let finishPoll!: (space: Space) => void;
    const inFlight = new Promise<Space>((resolve) => {
      finishPoll = resolve;
    });
    vi.mocked(getSpace)
      .mockResolvedValueOnce(draft)
      .mockReturnValueOnce(inFlight)
      .mockResolvedValue(published);
    const onReload = vi.fn();
    const panel = (shown: boolean) => (
      <SpaceView
        space={draft}
        sessionId="conv_1"
        ticketsActive={shown}
        onReloadSpace={onReload}
        toolbarTarget={null}
        renderToolbar={(button) => button}
      />
    );

    vi.useFakeTimers();
    try {
      const { rerender } = renderWithSpaces(panel(false));
      expect(getSpaceSessionStatus).not.toHaveBeenCalled();
      expect(getSpace).not.toHaveBeenCalled();

      rerender(panel(true));
      await act(() => vi.advanceTimersByTimeAsync(0));
      await act(() => vi.advanceTimersByTimeAsync(interval));
      expect(getSpaceSessionStatus).toHaveBeenCalledTimes(2);
      expect(getSpace).toHaveBeenCalledTimes(2);

      rerender(panel(false));
      finishPoll(published);
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(getSpaceSessionStatus).toHaveBeenCalledTimes(2);
      expect(getSpace).toHaveBeenCalledTimes(2);
      expect(onReload).not.toHaveBeenCalled();

      rerender(panel(true));
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(getSpaceSessionStatus).toHaveBeenCalledTimes(3);
      expect(getSpace).toHaveBeenCalledTimes(3);
      expect(onReload).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["running", "Building your space…"],
    ["needs_input", "Your space session is waiting for you."],
    ["unknown", /may still be working on it; not all of its sessions could be checked/],
    ["interrupted", "Your space session stopped"],
    ["idle", "Tell this session what it should build."],
  ])(
    "shows a %s space session's state, and releases an opening screen so it shows",
    async (status, text) => {
      beginSpaceOpening("draft", "Draft");
      vi.mocked(getSpaceSessionStatus).mockResolvedValue({ sessionId: "conv_1", status });
      vi.mocked(getSpace).mockResolvedValue(draft);
      renderView(draft);
      expect(await screen.findByText(text)).toBeInTheDocument();
      expect(useSpaceRailRequest.getState().opening).toBeNull();
    },
  );

  it("tells viewers who can't edit that the owner hasn't published it", async () => {
    vi.mocked(getSpaceSessionStatus).mockResolvedValue({ sessionId: null, status: "none" });
    const viewOnly = { ...draft, permissions: { ...draft.permissions, publish: false } };
    vi.mocked(getSpace).mockResolvedValue(viewOnly);
    renderView(viewOnly);
    expect(
      await screen.findByText("The space’s owner hasn’t published a version yet."),
    ).toBeInTheDocument();
  });

  it("shows an owner's template draft above the space, with its preview and publish", async () => {
    vi.mocked(getSpaceSessionStatus).mockResolvedValue({ sessionId: null, status: "none" });
    const template = { ...draft, share_mode: "template" as const, pending_revision_id: "rev-2" };
    vi.mocked(getSpace).mockResolvedValue(template);
    renderView(template);

    expect(await screen.findByRole("region", { name: "Template draft" })).toBeInTheDocument();
  });

  it("doesn't show a template draft where no revision is pending", async () => {
    vi.mocked(getSpaceSessionStatus).mockResolvedValue({ sessionId: null, status: "none" });
    vi.mocked(getSpace).mockResolvedValue(draft);
    renderView(draft);

    expect(await screen.findByText("Tell this session what it should build.")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Template draft" })).toBeNull();
  });

  it("reloads the space once a version is published", async () => {
    vi.mocked(getSpaceSessionStatus).mockResolvedValue({
      sessionId: "conv_1",
      status: "running",
    });
    vi.mocked(getSpace).mockResolvedValue({ ...draft, published_revision: "rev-2" });
    const onReload = renderView(draft);
    await waitFor(() => expect(onReload).toHaveBeenCalled());
  });
});
