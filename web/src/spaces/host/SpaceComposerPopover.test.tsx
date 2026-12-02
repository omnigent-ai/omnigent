import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { stubIOSKeyboard } from "@/test/iosKeyboard";
import {
  openSpaceComposerDock,
  resetSpaceComposerDock,
  useSpaceComposerDock,
} from "@/lib/spaceComposerDock";
import { resetSpaceRailRequests, useSpaceRailRequest } from "@/lib/spaceRailTabs";
import { clearSessionDrafts, setSessionDraft } from "@/lib/sessionDrafts";
import { SpaceComposerPopover, SpaceDraftBadge } from "./SpaceComposerPopover";

const entry = vi.hoisted(() => ({ failedUploads: [] as unknown[] }));
const device = vi.hoisted(() => ({ mobile: false }));
vi.mock("@/hooks/useConversationEntryState", () => ({
  useConversationEntryState: () => ({ failedUploads: entry.failedUploads }),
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
