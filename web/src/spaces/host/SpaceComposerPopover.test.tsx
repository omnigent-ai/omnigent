import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createRef } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { stubIOSKeyboard } from "@/test/iosKeyboard";
import {
  closeSpaceComposerDock,
  openSpaceComposerDock,
  reopenSpaceComposerDock,
  resetSpaceComposerDock,
  useSpaceComposerDock,
} from "@/lib/spaceComposerDock";
import { resetSpaceRailRequests, useSpaceRailRequest } from "@/lib/spaceRailTabs";
import { clearSessionDrafts, setSessionDraft } from "@/lib/sessionDrafts";
import {
  MobileHeaderControlsProvider,
  useSessionControlSlotOffered,
} from "@/shell/MobileHeaderControlsSlot";
import {
  HostedSpaceComposerPopover,
  SpaceComposerPopover,
  SpaceDraftBadge,
} from "./SpaceComposerPopover";

const entry = vi.hoisted(() => ({
  failedUploads: [] as unknown[],
  failedSendDraft: null as unknown,
  restoredSendDraft: null as unknown,
}));
const device = vi.hoisted(() => ({ mobile: false }));
vi.mock("@/hooks/useConversationEntryState", () => ({
  useConversationEntryState: () => ({
    failedUploads: entry.failedUploads,
    failedSendDraft: entry.failedSendDraft,
    restoredSendDraft: entry.restoredSendDraft,
  }),
}));
vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: () => device.mobile }));

const sessionId = "conv_story";

const anchor = { x: 40, y: 60, width: 120, height: 18 };

function renderPopover() {
  const area = createRef<HTMLDivElement>();
  return render(
    <div ref={area}>
      <SpaceComposerPopover spaceId="g1" sessionId={sessionId} areaRef={area} />
    </div>,
  );
}

function fillScreen() {
  useSpaceRailRequest.setState({ fullScreenSpaceId: "g1" });
}

beforeEach(() => {
  entry.failedUploads = [];
  entry.failedSendDraft = null;
  entry.restoredSendDraft = null;
  device.mobile = false;
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  resetSpaceComposerDock();
  resetSpaceRailRequests();
  clearSessionDrafts();
});

describe("the session's composer over a full screen space", () => {
  it("opens by Reply's selection and offers its body to the session page", () => {
    fillScreen();
    renderPopover();
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();

    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    expect(screen.getByRole("dialog", { name: "Reply" })).toBeInTheDocument();
    expect(useSpaceComposerDock.getState().element).toBe(
      screen.getByTestId("space-composer-popover-body"),
    );
  });

  it("shows nothing for another session's or space's dock", () => {
    fillScreen();
    renderPopover();
    act(() => openSpaceComposerDock("conv_other", "g1", anchor));
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();
    act(() => openSpaceComposerDock(sessionId, "g2", anchor));
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();
  });

  it("closes on Escape, giving the composer back to the session page", () => {
    fillScreen();
    renderPopover();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));

    fireEvent.keyDown(screen.getByRole("button", { name: /Exit full screen/ }), {
      key: "Escape",
    });
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();
    expect(useSpaceComposerDock.getState()).toMatchObject({ open: false, element: null });
  });

  it("closes on a click elsewhere, but not in the composer's own menus", () => {
    fillScreen();
    renderPopover();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    const menu = document.createElement("div");
    menu.setAttribute("role", "menu");
    document.body.append(menu);
    try {
      fireEvent.pointerDown(menu);
      expect(screen.getByTestId("space-composer-popover")).toBeInTheDocument();
      fireEvent.pointerDown(document.body);
      expect(screen.queryByTestId("space-composer-popover")).toBeNull();
    } finally {
      menu.remove();
    }
  });

  it("closes when focus goes back into the space's frame", async () => {
    fillScreen();
    renderPopover();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    const frame = document.createElement("iframe");
    document.body.append(frame);
    try {
      frame.focus();
      act(() => {
        window.dispatchEvent(new Event("blur"));
      });
      await waitFor(() => expect(screen.queryByTestId("space-composer-popover")).toBeNull());
    } finally {
      frame.remove();
    }
  });

  it("leaves full screen from its button, and forgets the dock once full screen ends", () => {
    fillScreen();
    renderPopover();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));

    fireEvent.click(screen.getByRole("button", { name: "Exit full screen, keeping the draft" }));
    expect(useSpaceRailRequest.getState().exitFullScreen).toEqual({ conversationId: sessionId });
    act(() => useSpaceRailRequest.setState({ fullScreenSpaceId: null }));
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();
    expect(useSpaceComposerDock.getState()).toMatchObject({ sessionId: null, open: false });
  });

  it("waits for full screen when opened from the space's page, then shows", () => {
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    renderPopover();
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();

    // The session's panel shows the space full screen a moment later.
    act(() => fillScreen());
    expect(screen.getByTestId("space-composer-popover")).toBeInTheDocument();
    expect(useSpaceComposerDock.getState()).toMatchObject({ sessionId, open: true, anchor });
  });

  it("closes when its page goes away, keeping where it was, but not on a quick remount", async () => {
    fillScreen();
    const first = renderPopover();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    // React's development double mount: unmounted and mounted again at once.
    first.unmount();
    renderPopover();
    await act(async () => {
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    expect(useSpaceComposerDock.getState().open).toBe(true);

    cleanup();
    await waitFor(() => expect(useSpaceComposerDock.getState().open).toBe(false));
    expect(useSpaceComposerDock.getState()).toMatchObject({ sessionId, spaceId: "g1", anchor });
  });

  it("says a message couldn't be sent while the session has a parked upload, and offers to leave full screen", () => {
    fillScreen();
    entry.failedUploads = [{ tempId: "t1" }];
    renderPopover();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn’t send a message · Leave full screen to retry",
    );
    fireEvent.click(screen.getByRole("button", { name: "Leave full screen to retry" }));
    expect(useSpaceRailRequest.getState().exitFullScreen).toEqual({ conversationId: sessionId });
  });

  it("caps the composer's quotes and attachments so Send stays in a short window, and settles", () => {
    onTestFinished(() => {
      vi.restoreAllMocks();
    });
    fillScreen();
    // A 416 tall space (400 of room inside its margins); the popover's fixed rows, Send among
    // them, are 100 tall. The draft's text is 44 tall, in an input region with 16 of padding;
    // its file and review-comment rows, one capped region, are 400. Capped elements shrink to
    // their cap, as the CSS does.
    const PADDING = 16;
    const NATURAL = { editor: 44, attachments: 400 };
    let popover: HTMLElement | null = null;
    const cap = (name: string, natural: number) => {
      const value = popover?.style.getPropertyValue(name);
      return value ? Math.min(natural, Number.parseInt(value, 10)) : natural;
    };
    const editorHeight = () => cap("--composer-editor-max-height", NATURAL.editor);
    const inputHeight = () => cap("--composer-input-max-height", PADDING + editorHeight());
    const heightOf = (element: HTMLElement): number => {
      if (element.dataset.testid === "area") return 416;
      if (element.tagName === "TEXTAREA") return editorHeight();
      if (element.hasAttribute("data-composer-input-area")) return inputHeight();
      if (element.hasAttribute("data-composer-attachments"))
        return cap("--composer-attachments-max-height", NATURAL.attachments);
      if (element.dataset.testid === "space-composer-popover")
        return 100 + inputHeight() + cap("--composer-attachments-max-height", NATURAL.attachments);
      return 0;
    };
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return heightOf(this);
    });
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return heightOf(this);
    });
    // A capped element still scrolls through all its content.
    vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      if (this.tagName === "TEXTAREA") return NATURAL.editor;
      if (this.hasAttribute("data-composer-input-area")) return PADDING + editorHeight();
      if (this.hasAttribute("data-composer-attachments")) return NATURAL.attachments;
      return heightOf(this);
    });
    let resize = () => {};
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback: () => void) {
          resize = callback;
        }
        observe() {}
        disconnect() {}
      },
    );
    const area = createRef<HTMLDivElement>();
    render(
      <div ref={area} data-testid="area">
        <SpaceComposerPopover spaceId="g1" sessionId={sessionId} areaRef={area} />
      </div>,
    );
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    popover = screen.getByTestId("space-composer-popover");
    // The session page's composer renders into the body: its text and its attachment region.
    const body = screen.getByTestId("space-composer-popover-body");
    const input = document.createElement("div");
    input.setAttribute("data-composer-input-area", "");
    const editor = document.createElement("textarea");
    input.append(editor);
    const attachments = document.createElement("div");
    attachments.setAttribute("data-composer-attachments", "");
    body.append(input, attachments);

    const caps = () =>
      [
        "--composer-input-max-height",
        "--composer-editor-max-height",
        "--composer-attachments-max-height",
      ]
        .map((name) => popover?.style.getPropertyValue(name))
        .join("/");
    const rounds: string[] = [];
    for (let round = 0; round < 4; round += 1) {
      act(() => resize());
      rounds.push(caps());
    }
    // The first measure caps the attachments (the short text keeps its height); then it stays put.
    expect(rounds).toEqual(Array(4).fill("60px/44px/240px"));
    expect(heightOf(popover)).toBeLessThanOrEqual(400);

    // The viewer types more: the text grows past its share, and the room is shared again. The
    // editor's cap leaves room for the region's padding, so the whole popover still fits.
    NATURAL.editor = 284;
    fireEvent.input(editor);
    for (let round = 0; round < 3; round += 1) act(() => resize());
    expect(caps()).toBe("180px/164px/120px");
    expect(heightOf(popover)).toBeLessThanOrEqual(400);
    expect(popover).toHaveAttribute("data-composer-budget");
    expect(popover.style.top).toBe("8px");
  });

  it("shows the composer's host, permission and harness controls in the phone sheet", () => {
    fillScreen();
    device.mobile = true;
    function ComposerControls() {
      const host = useSessionControlSlotOffered(sessionId, "host");
      const permission = useSessionControlSlotOffered(sessionId, "permission");
      const harness = useSessionControlSlotOffered(sessionId, "harness");
      return <output data-testid="offered">{[host, permission, harness].join(",")}</output>;
    }
    const area = createRef<HTMLDivElement>();
    render(
      <MobileHeaderControlsProvider>
        <div ref={area}>
          <SpaceComposerPopover spaceId="g1" sessionId={sessionId} areaRef={area} />
        </div>
        <ComposerControls />
      </MobileHeaderControlsProvider>,
    );
    expect(screen.getByTestId("offered")).toHaveTextContent("false,false,false");
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    expect(screen.getByTestId("space-composer-sheet-controls")).toBeInTheDocument();
    expect(screen.getByTestId("offered")).toHaveTextContent("true,true,true");
  });

  it("is a sheet along the bottom on a phone, above the iOS keyboard", () => {
    const setKeyboardHeight = stubIOSKeyboard();
    fillScreen();
    device.mobile = true;
    renderPopover();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    const sheet = screen.getByRole("dialog");
    expect(sheet.className).toContain("fixed inset-x-0 bottom-0");
    expect(sheet.style.bottom).toBe("");

    setKeyboardHeight(336);
    expect(sheet.style.bottom).toBe("336px");
    setKeyboardHeight(0);
    expect(sheet.style.bottom).toBe("");
  });
});

describe("moving the composer over the space", () => {
  // jsdom lays nothing out: the space is 1000 × 700 and the popover 576 × 200.
  let AREA = { width: 1000, height: 700 };
  const SIZE = { width: 576, height: 200 };
  // The popover re-measures on its observers; a test resizes the space through them.
  let resized: () => void = () => {};
  beforeEach(() => {
    AREA = { width: 1000, height: 700 };
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback: () => void) {
          resized = callback;
        }
        observe() {}
        disconnect() {}
      },
    );
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(() => AREA.width);
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(() => AREA.height);
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return this.dataset.testid === "space-composer-popover" ? SIZE.width : 0;
    });
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return this.dataset.testid === "space-composer-popover" ? SIZE.height : 0;
    });
  });
  afterEach(() => vi.restoreAllMocks());

  const popover = () => screen.getByTestId("space-composer-popover");
  const at = () => ({ left: popover().style.left, top: popover().style.top });
  const handle = () => screen.getByTestId("space-composer-drag-handle");
  const dragFrom = (element: Element, by: { x: number; y: number }) => {
    fireEvent.pointerDown(element, { pointerId: 1, button: 0, clientX: 300, clientY: 300 });
    fireEvent.pointerMove(handle(), {
      pointerId: 1,
      clientX: 300 + by.x,
      clientY: 300 + by.y,
    });
    fireEvent.pointerUp(handle(), { pointerId: 1, clientX: 300 + by.x, clientY: 300 + by.y });
  };
  function openByReply() {
    fillScreen();
    renderPopover();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    // By the selection: centered under it, kept inside the space.
    expect(at()).toEqual({ left: "8px", top: "86px" });
  }

  it("moves by its top row, staying inside the space", () => {
    openByReply();
    dragFrom(handle(), { x: 120, y: 200 });
    expect(at()).toEqual({ left: "128px", top: "286px" });
    // Past the space's edges it stops at the margin.
    dragFrom(handle(), { x: 5000, y: 5000 });
    expect(at()).toEqual({
      left: `${AREA.width - SIZE.width - 8}px`,
      top: `${AREA.height - SIZE.height - 8}px`,
    });
    // The space shrinks: the moved popover is kept inside it still.
    AREA = { width: 800, height: 500 };
    act(() => resized());
    expect(at()).toEqual({ left: "216px", top: "292px" });
  });

  it("moves from anywhere on its top row, but not from the row's own button", () => {
    openByReply();
    // The row's empty middle, between the keyboard Move control and Exit.
    dragFrom(handle().querySelector(":scope > span")!, { x: 40, y: 40 });
    expect(at()).toEqual({ left: "48px", top: "126px" });
    dragFrom(screen.getByRole("button", { name: "Exit full screen, keeping the draft" }), {
      x: 200,
      y: 200,
    });
    expect(at()).toEqual({ left: "48px", top: "126px" });
  });

  it("moves with the grip's arrow keys, and goes back by the selection on a double-click", () => {
    openByReply();
    const grip = screen.getByRole("button", { name: "Move the reply box" });
    fireEvent.keyDown(grip, { key: "ArrowRight" });
    fireEvent.keyDown(grip, { key: "ArrowDown", shiftKey: true });
    expect(at()).toEqual({ left: "24px", top: "150px" });
    fireEvent.doubleClick(handle());
    expect(at()).toEqual({ left: "8px", top: "86px" });
    expect(useSpaceComposerDock.getState().moved).toBeNull();
  });

  it("keeps where it was moved when reopened, and a new Reply opens it by its selection", () => {
    openByReply();
    dragFrom(handle(), { x: 100, y: 100 });
    act(() => closeSpaceComposerDock());
    act(() => reopenSpaceComposerDock(sessionId, "g1"));
    expect(at()).toEqual({ left: "108px", top: "186px" });
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    expect(at()).toEqual({ left: "8px", top: "86px" });
  });

  it("doesn't move on a phone, where it is a sheet", () => {
    device.mobile = true;
    fillScreen();
    renderPopover();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    expect(screen.queryByRole("button", { name: "Move the reply box" })).toBeNull();
    dragFrom(handle(), { x: 100, y: 100 });
    expect(useSpaceComposerDock.getState().moved).toBeNull();
  });
});

describe("the draft badge on the Open session button", () => {
  it("shows Couldn't send once a send from the closed popover parks its upload, with an empty draft", () => {
    fillScreen();
    const area = createRef<HTMLDivElement>();
    const view = render(
      <div ref={area}>
        <SpaceComposerPopover spaceId="g1" sessionId={sessionId} areaRef={area} />
        <SpaceDraftBadge sessionId={sessionId} />
      </div>,
    );
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    // Sending closes it; the draft is empty now.
    act(() => useSpaceComposerDock.setState({ open: false }));
    expect(screen.queryByRole("button", { name: /Draft|Couldn’t send/ })).toBeNull();

    // The attachment fails to upload, and the session parks the message.
    entry.failedUploads = [{ tempId: "t1" }];
    view.rerender(
      <div ref={area}>
        <SpaceComposerPopover spaceId="g1" sessionId={sessionId} areaRef={area} />
        <SpaceDraftBadge sessionId={sessionId} />
      </div>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Couldn’t send" }));
    expect(screen.getByRole("dialog", { name: "Reply" })).toHaveTextContent(
      "Couldn’t send a message",
    );
  });

  it("shows for this space while another space's dock is open beside the same session", () => {
    fillScreen();
    act(() => setSessionDraft(sessionId, { text: "Earlier note", files: [] }));
    // A dock left open for another space, whose popover is gone.
    act(() => openSpaceComposerDock(sessionId, "g_other", anchor));
    render(<SpaceDraftBadge sessionId={sessionId} />);
    expect(screen.getByRole("button", { name: "Draft" })).toBeInTheDocument();
  });

  it("shows the closed composer's draft and reopens it where it was", () => {
    fillScreen();
    render(<SpaceDraftBadge sessionId={sessionId} />);
    expect(screen.queryByRole("button")).toBeNull();

    act(() =>
      setSessionDraft(sessionId, {
        text: "> Signups climbed\n\nMake it bars",
        files: [],
        replyDraft: {
          version: 1,
          quotes: [{ before: "", text: "Signups climbed" }],
          text: "Make it bars",
        },
      }),
    );
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    // Hidden while the composer is open.
    expect(screen.queryByRole("button")).toBeNull();
    act(() => useSpaceComposerDock.setState({ open: false }));

    fireEvent.click(screen.getByRole("button", { name: "Draft · 1 quote" }));
    expect(useSpaceComposerDock.getState()).toMatchObject({
      sessionId,
      spaceId: "g1",
      open: true,
      anchor,
    });
  });
});

describe("a session's composer over a space shown outside any session", () => {
  const sent = vi.fn();
  // Each send it makes is s1, s2, ... in turn.
  let submissions = 0;
  beforeEach(() => {
    submissions = 0;
  });
  function HeldComposer({
    sessionId: held,
    onSent,
    onSubmission,
  }: {
    sessionId: string;
    onSent: () => void;
    onSubmission: (stableId: string) => void;
  }) {
    return (
      <button
        type="button"
        onClick={() => {
          sent(held);
          onSubmission(`s${(submissions += 1)}`);
          onSent();
        }}
      >
        Send to {held}
      </button>
    );
  }
  function renderHosted() {
    const area = createRef<HTMLDivElement>();
    return render(
      <div ref={area}>
        <HostedSpaceComposerPopover spaceId="g1" areaRef={area} Composer={HeldComposer} />
      </div>,
    );
  }

  it("opens by Reply with the space session's composer in it, not the session page's", () => {
    renderHosted();
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();
    // Another space's dock shows nothing here.
    act(() => openSpaceComposerDock(sessionId, "g2", anchor));
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();

    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    expect(screen.getByRole("dialog", { name: "Reply" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: `Send to ${sessionId}` })).toBeInTheDocument();
    // The session page's composer isn't asked to render here, and there's no full screen to leave.
    expect(useSpaceComposerDock.getState().element).toBeNull();
    expect(screen.queryByRole("button", { name: /Exit full screen/ })).toBeNull();
  });

  it("closes once its composer sends, and from its close button", () => {
    renderHosted();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    fireEvent.click(screen.getByRole("button", { name: `Send to ${sessionId}` }));
    expect(sent).toHaveBeenCalledWith(sessionId);
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();

    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    fireEvent.click(screen.getByRole("button", { name: "Close, keeping the draft" }));
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();
  });

  it("opens again when a send it closed for can't upload, offering the session's Retry", () => {
    const area = createRef<HTMLDivElement>();
    const hosted = () => (
      <MemoryRouter>
        <div ref={area}>
          <HostedSpaceComposerPopover spaceId="g1" areaRef={area} Composer={HeldComposer} />
        </div>
      </MemoryRouter>
    );
    const view = render(hosted());
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    fireEvent.click(screen.getByRole("button", { name: `Send to ${sessionId}` }));
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();

    // The upload fails after the popover closed: the message is parked in the session.
    entry.failedUploads = [{ tempId: "upload", stableId: "s1" }];
    view.rerender(hosted());
    expect(screen.getByRole("alert")).toHaveTextContent("Couldn’t send a message");
    expect(screen.getByRole("link", { name: "Open session to retry" })).toHaveAttribute(
      "href",
      `/c/${sessionId}`,
    );
    expect(screen.queryByRole("button", { name: "Leave full screen to retry" })).toBeNull();
  });

  it("opens again when a text send it closed for fails, saying the draft is back once it is", () => {
    const area = createRef<HTMLDivElement>();
    const hosted = (active = true) => (
      <div ref={area}>
        <HostedSpaceComposerPopover
          spaceId="g1"
          areaRef={area}
          Composer={HeldComposer}
          active={active}
        />
      </div>
    );
    const view = render(hosted());
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    fireEvent.click(screen.getByRole("button", { name: `Send to ${sessionId}` }));
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();

    // The send's request fails: the session keeps its text for the composer to restore.
    const failed = { conversationId: sessionId, text: "Ship it", files: [], stableId: "s1" };
    entry.failedSendDraft = failed;
    view.rerender(hosted());
    expect(screen.getByRole("button", { name: `Send to ${sessionId}` })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    // The composer puts the text back.
    entry.failedSendDraft = null;
    entry.restoredSendDraft = { ...failed, delivered: false };
    view.rerender(hosted());
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn’t send the message; it’s back in the draft.",
    );

    // Closed again, the notice goes with it.
    fireEvent.click(screen.getByRole("button", { name: "Close, keeping the draft" }));
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    expect(screen.queryByRole("alert")).toBeNull();

    // A failure the composer couldn't put back, as the viewer had typed since, says only that.
    fireEvent.click(screen.getByRole("button", { name: `Send to ${sessionId}` }));
    entry.failedSendDraft = { ...failed, stableId: "s2" };
    view.rerender(hosted());
    entry.failedSendDraft = null;
    view.rerender(hosted());
    expect(screen.getByRole("alert")).toHaveTextContent(/^Couldn’t send the message\.$/);
  });

  it("closes while its page hides the space, and shows a failure from then once the space is back", () => {
    const area = createRef<HTMLDivElement>();
    const hosted = (active: boolean) => (
      <div ref={area}>
        <HostedSpaceComposerPopover
          spaceId="g1"
          areaRef={area}
          Composer={HeldComposer}
          active={active}
        />
      </div>
    );
    const view = render(hosted(true));
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    fireEvent.click(screen.getByRole("button", { name: `Send to ${sessionId}` }));
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));

    view.rerender(hosted(false));
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();
    expect(useSpaceComposerDock.getState().open).toBe(false);
    // The send fails while the space is hidden: nothing opens over the hidden page.
    const failed = { conversationId: sessionId, text: "Ship it", files: [], stableId: "s1" };
    entry.failedSendDraft = failed;
    view.rerender(hosted(false));
    expect(useSpaceComposerDock.getState().open).toBe(false);
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();
    // The session's chat panel, still showing, puts the text back into the shared draft.
    entry.failedSendDraft = null;
    entry.restoredSendDraft = { ...failed, delivered: false };
    view.rerender(hosted(false));
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();

    view.rerender(hosted(true));
    expect(screen.getByRole("button", { name: `Send to ${sessionId}` })).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn’t send the message; it’s back in the draft.",
    );
  });

  it("leaves an Escape that cancels IME composition to the input method", () => {
    renderHosted();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    const control = screen.getByRole("button", { name: `Send to ${sessionId}` });
    fireEvent.keyDown(control, { key: "Escape", isComposing: true });
    fireEvent.keyDown(control, { key: "Escape", keyCode: 229 });
    // Composing, as the input method reports it to the popover.
    fireEvent.compositionStart(control);
    fireEvent.keyDown(control, { key: "Escape" });
    expect(screen.getByTestId("space-composer-popover")).toBeInTheDocument();
    fireEvent.compositionEnd(control);
    fireEvent.keyDown(control, { key: "Escape" });
    expect(screen.queryByTestId("space-composer-popover")).toBeNull();
  });

  it("closes when the page showing the space goes", async () => {
    const view = renderHosted();
    act(() => openSpaceComposerDock(sessionId, "g1", anchor));
    view.unmount();
    await waitFor(() => expect(useSpaceComposerDock.getState().open).toBe(false));
  });
});
