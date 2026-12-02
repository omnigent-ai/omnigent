import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { stubIOSKeyboard } from "@/test/iosKeyboard";
import {
  openGadgetComposerDock,
  resetGadgetComposerDock,
  useGadgetComposerDock,
} from "@/lib/gadgetComposerDock";
import { resetGadgetRailRequests, useGadgetRailRequest } from "@/lib/gadgetRailTabs";
import { clearSessionDrafts, setSessionDraft } from "@/lib/sessionDrafts";
import { GadgetComposerPopover, GadgetDraftBadge } from "./GadgetComposerPopover";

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
      <GadgetComposerPopover gadgetId="g1" sessionId={sessionId} areaRef={area} />
    </div>,
  );
}

function fillScreen() {
  useGadgetRailRequest.setState({ fullScreenGadgetId: "g1" });
}

beforeEach(() => {
  entry.failedUploads = [];
  device.mobile = false;
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  resetGadgetComposerDock();
  resetGadgetRailRequests();
  clearSessionDrafts();
});

describe("the session's composer over a full screen gadget", () => {
  it("opens by Reply's selection and offers its body to the session page", () => {
    fillScreen();
    renderPopover();
    expect(screen.queryByTestId("gadget-composer-popover")).toBeNull();

    act(() => openGadgetComposerDock(sessionId, "g1", anchor));
    expect(screen.getByRole("dialog", { name: "Reply" })).toBeInTheDocument();
    expect(useGadgetComposerDock.getState().element).toBe(
      screen.getByTestId("gadget-composer-popover-body"),
    );
  });

  it("shows nothing for another session's or gadget's dock", () => {
    fillScreen();
    renderPopover();
    act(() => openGadgetComposerDock("conv_other", "g1", anchor));
    expect(screen.queryByTestId("gadget-composer-popover")).toBeNull();
    act(() => openGadgetComposerDock(sessionId, "g2", anchor));
    expect(screen.queryByTestId("gadget-composer-popover")).toBeNull();
  });

  it("closes on Escape, giving the composer back to the session page", () => {
    fillScreen();
    renderPopover();
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));

    fireEvent.keyDown(screen.getByRole("button", { name: /Exit full screen/ }), {
      key: "Escape",
    });
    expect(screen.queryByTestId("gadget-composer-popover")).toBeNull();
    expect(useGadgetComposerDock.getState()).toMatchObject({ open: false, element: null });
  });

  it("closes on a click elsewhere, but not in the composer's own menus", () => {
    fillScreen();
    renderPopover();
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));
    const menu = document.createElement("div");
    menu.setAttribute("role", "menu");
    document.body.append(menu);
    try {
      fireEvent.pointerDown(menu);
      expect(screen.getByTestId("gadget-composer-popover")).toBeInTheDocument();
      fireEvent.pointerDown(document.body);
      expect(screen.queryByTestId("gadget-composer-popover")).toBeNull();
    } finally {
      menu.remove();
    }
  });

  it("closes when focus goes back into the gadget's frame", async () => {
    fillScreen();
    renderPopover();
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));
    const frame = document.createElement("iframe");
    document.body.append(frame);
    try {
      frame.focus();
      act(() => {
        window.dispatchEvent(new Event("blur"));
      });
      await waitFor(() => expect(screen.queryByTestId("gadget-composer-popover")).toBeNull());
    } finally {
      frame.remove();
    }
  });

  it("leaves full screen from its button, and forgets the dock once full screen ends", () => {
    fillScreen();
    renderPopover();
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));

    fireEvent.click(screen.getByRole("button", { name: "Exit full screen, keeping the draft" }));
    expect(useGadgetRailRequest.getState().exitFullScreen).toEqual({ conversationId: sessionId });
    act(() => useGadgetRailRequest.setState({ fullScreenGadgetId: null }));
    expect(screen.queryByTestId("gadget-composer-popover")).toBeNull();
    expect(useGadgetComposerDock.getState()).toMatchObject({ sessionId: null, open: false });
  });

  it("waits for full screen when opened from the gadget's page, then shows", () => {
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));
    renderPopover();
    expect(screen.queryByTestId("gadget-composer-popover")).toBeNull();

    // The session's panel shows the gadget full screen a moment later.
    act(() => fillScreen());
    expect(screen.getByTestId("gadget-composer-popover")).toBeInTheDocument();
    expect(useGadgetComposerDock.getState()).toMatchObject({ sessionId, open: true, anchor });
  });

  it("doesn't clip the composer's menus, which open above it", () => {
    fillScreen();
    renderPopover();
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));
    expect(screen.getByRole("dialog").className).not.toMatch(/overflow-/);
  });

  it("closes when its page goes away, keeping where it was, but not on a quick remount", async () => {
    fillScreen();
    const first = renderPopover();
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));
    // React's development double mount: unmounted and mounted again at once.
    first.unmount();
    renderPopover();
    await act(async () => {
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    expect(useGadgetComposerDock.getState().open).toBe(true);

    cleanup();
    await waitFor(() => expect(useGadgetComposerDock.getState().open).toBe(false));
    expect(useGadgetComposerDock.getState()).toMatchObject({ sessionId, gadgetId: "g1", anchor });
  });

  it("says a message couldn't be sent while the session has a parked upload, and offers to leave full screen", () => {
    fillScreen();
    entry.failedUploads = [{ tempId: "t1" }];
    renderPopover();
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn’t send a message · Leave full screen to retry",
    );
    fireEvent.click(screen.getByRole("button", { name: "Leave full screen to retry" }));
    expect(useGadgetRailRequest.getState().exitFullScreen).toEqual({ conversationId: sessionId });
  });

  it("is a sheet along the bottom on a phone, above the iOS keyboard", () => {
    const setKeyboardHeight = stubIOSKeyboard();
    fillScreen();
    device.mobile = true;
    renderPopover();
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));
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
        <GadgetComposerPopover gadgetId="g1" sessionId={sessionId} areaRef={area} />
        <GadgetDraftBadge sessionId={sessionId} />
      </div>,
    );
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));
    // Sending closes it; the draft is empty now.
    act(() => useGadgetComposerDock.setState({ open: false }));
    expect(screen.queryByRole("button", { name: /Draft|Couldn’t send/ })).toBeNull();

    // The attachment fails to upload, and the session parks the message.
    entry.failedUploads = [{ tempId: "t1" }];
    view.rerender(
      <div ref={area}>
        <GadgetComposerPopover gadgetId="g1" sessionId={sessionId} areaRef={area} />
        <GadgetDraftBadge sessionId={sessionId} />
      </div>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Couldn’t send" }));
    expect(screen.getByRole("dialog", { name: "Reply" })).toHaveTextContent(
      "Couldn’t send a message",
    );
  });

  it("shows for this gadget while another gadget's dock is open beside the same session", () => {
    fillScreen();
    act(() => setSessionDraft(sessionId, { text: "Earlier note", files: [] }));
    // A dock left open for another gadget, whose popover is gone.
    act(() => openGadgetComposerDock(sessionId, "g_other", anchor));
    render(<GadgetDraftBadge sessionId={sessionId} />);
    expect(screen.getByRole("button", { name: "Draft" })).toBeInTheDocument();
  });

  it("shows the closed composer's draft and reopens it where it was", () => {
    fillScreen();
    render(<GadgetDraftBadge sessionId={sessionId} />);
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
    act(() => openGadgetComposerDock(sessionId, "g1", anchor));
    // Hidden while the composer is open.
    expect(screen.queryByRole("button")).toBeNull();
    act(() => useGadgetComposerDock.setState({ open: false }));

    fireEvent.click(screen.getByRole("button", { name: "Draft · 1 quote" }));
    expect(useGadgetComposerDock.getState()).toMatchObject({
      sessionId,
      gadgetId: "g1",
      open: true,
      anchor,
    });
  });
});
