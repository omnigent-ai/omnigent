// Guards dragging the chat transcript down to close the phone keyboard, web swipe and iOS native.
import { cleanup, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import { stubIOSKeyboard } from "@/test/iosKeyboard";

import {
  composerDismissPadding,
  isKeyboardDismissDirection,
  KEYBOARD_DISMISS_DRAG_PX,
  shouldDismissKeyboardOnDrag,
  useSwipeDownDismissesKeyboard,
} from "./useSwipeDownDismissesKeyboard";

describe("shouldDismissKeyboardOnDrag", () => {
  const start = { x: 100, y: 200 };

  it("dismisses on a mostly vertical downward drag past the threshold", () => {
    expect(
      shouldDismissKeyboardOnDrag(start, { x: 100, y: 200 + KEYBOARD_DISMISS_DRAG_PX }, true),
    ).toBe(true);
    expect(shouldDismissKeyboardOnDrag(start, { x: 110, y: 240 }, true)).toBe(true);
  });

  it("keeps short, upward, and sideways drags", () => {
    expect(
      shouldDismissKeyboardOnDrag(start, { x: 100, y: 200 + KEYBOARD_DISMISS_DRAG_PX - 1 }, true),
    ).toBe(false);
    expect(shouldDismissKeyboardOnDrag(start, { x: 100, y: 140 }, true)).toBe(false);
    expect(shouldDismissKeyboardOnDrag(start, { x: 140, y: 240 }, true)).toBe(false);
  });

  it("never dismisses while the keyboard is closed", () => {
    expect(shouldDismissKeyboardOnDrag(start, { x: 100, y: 300 }, false)).toBe(false);
  });

  it("shares one direction rule for holding the transcript and dismissing", () => {
    expect(isKeyboardDismissDirection(start, { x: 105, y: 210 })).toBe(true);
    // About 35° off vertical: too diagonal to dismiss, so it must not be held either.
    expect(isKeyboardDismissDirection(start, { x: 107, y: 210 })).toBe(false);
    expect(isKeyboardDismissDirection(start, start)).toBe(false);
  });
});

/** Dispatch a one-finger touch event at (x, y) and `time` ms; returns the event. */
function touch(target: Element, type: string, x: number, y: number, time: number): Event {
  const event = new Event(type, { bubbles: true, cancelable: true });
  const touches = type === "touchend" || type === "touchcancel" ? [] : [{ clientX: x, clientY: y }];
  Object.defineProperty(event, "touches", { value: touches });
  Object.defineProperty(event, "timeStamp", { value: time });
  target.dispatchEvent(event);
  return event;
}

/** Drag by (dx, dy) in `steps` moves, then lift; returns each move event. */
function drag(target: Element, { x = 100, y = 200, dx = 0, dy = 0, steps = 4, holdMs = 0 }) {
  touch(target, "touchstart", x, y, 0);
  const moves = Array.from({ length: steps }, (_, step) =>
    touch(
      target,
      "touchmove",
      x + (dx * (step + 1)) / steps,
      y + (dy * (step + 1)) / steps,
      holdMs + 16 * (step + 1),
    ),
  );
  touch(target, "touchend", 0, 0, holdMs + 16 * (steps + 1));
  return moves;
}

/** Touch down at the first point, move through the rest, then lift; returns each move event. */
function path(target: Element, points: [number, number][]) {
  const [[x, y], ...rest] = points;
  touch(target, "touchstart", x, y, 0);
  const moves = rest.map(([moveX, moveY], index) =>
    touch(target, "touchmove", moveX, moveY, 16 * (index + 1)),
  );
  touch(target, "touchend", 0, 0, 16 * (rest.length + 1));
  return moves;
}

function prevented(moves: Event[]): boolean {
  return moves.some((move) => move.defaultPrevented);
}

async function settleFocus() {
  await Promise.resolve();
}

let setKeyboardHeight: (height: number) => void;
let scroller: HTMLDivElement;
let composer: HTMLTextAreaElement;

beforeEach(() => {
  setKeyboardHeight = stubIOSKeyboard();
  scroller = document.createElement("div");
  composer = document.createElement("textarea");
  document.body.append(scroller, composer);
});

afterEach(() => {
  cleanup();
  scroller.remove();
  composer.remove();
  vi.unstubAllGlobals();
});

let swipeFlagOn = true;

/** Render the hook with swipe_dismiss_keyboard; set `swipeFlagOn` and rerender to flip it while mounted. */
function renderSwipe(enabled = true) {
  swipeFlagOn = enabled;
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(
      CapabilitiesContext.Provider,
      {
        value: {
          ...SERVER_INFO_OFFLINE_FALLBACK,
          features: { swipe_dismiss_keyboard: swipeFlagOn },
        },
      },
      children,
    );
  return renderHook(() => useSwipeDownDismissesKeyboard(scroller), { wrapper });
}

async function openKeyboard() {
  composer.focus();
  setKeyboardHeight(300);
  await settleFocus();
}

describe("useSwipeDownDismissesKeyboard", () => {
  it("hides the keyboard on a downward swipe without scrolling the transcript", async () => {
    renderSwipe();
    await openKeyboard();

    const moves = drag(scroller, { dy: 60 });

    expect(document.activeElement).not.toBe(composer);
    expect(moves.every((move) => move.defaultPrevented)).toBe(true);
  });

  it("leaves upward and sideways drags to scrolling and the sidebar swipe", async () => {
    renderSwipe();
    await openKeyboard();

    const upward = drag(scroller, { dy: -60 });
    const sideways = drag(scroller, { dx: 80, dy: 20 });

    expect(document.activeElement).toBe(composer);
    expect([...upward, ...sideways].some((move) => move.defaultPrevented)).toBe(false);
  });

  it("lets a diagonal drag about 35° off vertical scroll", async () => {
    renderSwipe();
    await openKeyboard();

    const moves = drag(scroller, { dx: 42, dy: 60 });

    expect(prevented(moves)).toBe(false);
    expect(document.activeElement).toBe(composer);
  });

  it("waits past landing jitter before classifying, so a following upward drag scrolls", async () => {
    renderSwipe();
    await openKeyboard();

    const moves = path(scroller, [
      [100, 200],
      [100, 201],
      [101, 203],
      [100, 190],
      [100, 150],
      [100, 260],
    ]);

    expect(prevented(moves)).toBe(false);
    expect(document.activeElement).toBe(composer);
  });

  it("leaves a sideways drag over a code block to the block's own scroll", async () => {
    const codeBlock = document.createElement("pre");
    scroller.append(codeBlock);
    renderSwipe();
    await openKeyboard();

    const moves = path(codeBlock, [
      [200, 200],
      [201, 202],
      [180, 203],
      [140, 205],
      [100, 206],
    ]);

    expect(prevented(moves)).toBe(false);
    expect(document.activeElement).toBe(composer);
  });

  it("ignores drags that start in the focused field or another editable field", async () => {
    const cardAnswer = document.createElement("textarea");
    const cardInput = document.createElement("input");
    scroller.append(cardAnswer, cardInput);
    renderSwipe();
    cardAnswer.focus();
    setKeyboardHeight(300);
    await settleFocus();

    const inFocused = drag(cardAnswer, { dy: 60 });
    const inOtherField = drag(cardInput, { dy: 60 });

    expect(prevented([...inFocused, ...inOtherField])).toBe(false);
    expect(document.activeElement).toBe(cardAnswer);
  });

  it("ignores swipes from the left edge and after a long press", async () => {
    renderSwipe();
    await openKeyboard();

    const fromEdge = drag(scroller, { x: 10, dy: 60 });
    const afterHold = drag(scroller, { dy: 60, holdMs: 400 });

    expect(document.activeElement).toBe(composer);
    expect([...fromEdge, ...afterHold].some((move) => move.defaultPrevented)).toBe(false);
  });

  it("does nothing without a focused field or a docked keyboard", async () => {
    renderSwipe();
    expect(drag(scroller, { dy: 60 }).some((move) => move.defaultPrevented)).toBe(false);

    // A hardware keyboard focuses the field without docking the on-screen keyboard.
    composer.focus();
    await settleFocus();
    expect(drag(scroller, { dy: 60 }).some((move) => move.defaultPrevented)).toBe(false);
    expect(document.activeElement).toBe(composer);
  });

  it("detaches once the keyboard closes and on unmount", async () => {
    const { unmount } = renderSwipe();
    await openKeyboard();
    drag(scroller, { dy: 60 });
    setKeyboardHeight(0);
    await settleFocus();

    expect(drag(scroller, { dy: 60 }).some((move) => move.defaultPrevented)).toBe(false);

    await openKeyboard();
    unmount();
    expect(drag(scroller, { dy: 60 }).some((move) => move.defaultPrevented)).toBe(false);
    expect(document.activeElement).toBe(composer);

    // A focus change queued just before teardown must not reattach the listeners.
    composer.blur();
    await settleFocus();
    const late = renderSwipe();
    composer.focus();
    late.unmount();
    await settleFocus();
    expect(drag(scroller, { dy: 60 }).some((move) => move.defaultPrevented)).toBe(false);
    expect(document.activeElement).toBe(composer);
  });

  it("works in a mobile browser outside the iOS app", async () => {
    vi.stubGlobal("omnigentNative", undefined);
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query === "(pointer: coarse)",
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    renderSwipe();
    composer.focus();
    await settleFocus();

    const moves = drag(scroller, { dy: 60 });

    expect(document.activeElement).not.toBe(composer);
    expect(moves.every((move) => move.defaultPrevented)).toBe(true);
  });

  it("leaves drags to scrolling with swipe_dismiss_keyboard off", async () => {
    renderSwipe(false);
    await openKeyboard();

    expect(prevented(drag(scroller, { dy: 60 }))).toBe(false);
    expect(document.activeElement).toBe(composer);
  });
});

describe("composerDismissPadding", () => {
  it("measures from the composer's top edge down to the keyboard", () => {
    expect(composerDismissPadding(400.4, 544)).toBe(144);
    expect(composerDismissPadding(600, 544)).toBe(0);
  });
});

describe("useSwipeDownDismissesKeyboard in an iOS app that dismisses natively", () => {
  let setInteractiveKeyboardDismiss: ReturnType<typeof vi.fn>;
  let surface: HTMLDivElement;
  let composerTop: number;
  let resizeObservers: { callback: () => void; targets: Set<Element> }[];

  /** Deliver a resize to the observers watching `target`, as layout does. */
  function resize(target: Element) {
    for (const observer of resizeObservers) if (observer.targets.has(target)) observer.callback();
  }

  beforeEach(() => {
    setInteractiveKeyboardDismiss = vi.fn();
    setKeyboardHeight = stubIOSKeyboard({ setInteractiveKeyboardDismiss });
    surface = document.createElement("div");
    surface.setAttribute("data-chat-surface", "");
    const form = document.createElement("form");
    form.setAttribute("data-chat-composer", "");
    composerTop = 400;
    form.getBoundingClientRect = () => ({ top: composerTop }) as DOMRect;
    surface.append(scroller, form);
    form.append(composer);
    document.body.append(surface);
    resizeObservers = [];
    vi.stubGlobal(
      "ResizeObserver",
      class {
        targets = new Set<Element>();
        callback: () => void;
        constructor(callback: () => void) {
          this.callback = callback;
          resizeObservers.push(this);
        }
        observe(target: Element) {
          this.targets.add(target);
        }
        unobserve(target: Element) {
          this.targets.delete(target);
        }
        disconnect() {
          this.targets.clear();
        }
      },
    );
  });

  afterEach(() => surface.remove());

  it("starts UIKit's dismissal at the composer and leaves the drag to UIKit", async () => {
    surface.classList.add("app-shell");
    // When the keyboard's frame arrives, the shell hasn't shrunk yet: the composer is still low.
    composerTop = 780;
    renderSwipe();
    await openKeyboard();
    expect(setInteractiveKeyboardDismiss).toHaveBeenLastCalledWith(0);

    // A frame later the shell takes its new height and carries the same-sized composer up.
    composerTop = 400;
    resize(surface);

    expect(setInteractiveKeyboardDismiss).toHaveBeenLastCalledWith(844 - 300 - 400);
    expect(prevented(drag(scroller, { dy: 60 }))).toBe(false);
  });

  it("releases focus once a drag has closed the keyboard, so a tap reopens it", async () => {
    renderSwipe();
    await openKeyboard();

    // The finger lifts with the keyboard partway down; UIKit finishes closing it.
    touch(scroller, "touchstart", 200, 300, 0);
    setKeyboardHeight(150);
    touch(scroller, "touchend", 0, 0, 16);
    expect(document.activeElement).toBe(composer);
    setKeyboardHeight(0);

    expect(document.activeElement).not.toBe(composer);
  });

  it("keeps focus when the keyboard closes with no drag, as when a hardware keyboard connects", async () => {
    renderSwipe();
    await openKeyboard();

    // A connected hardware keyboard leaves only the floating bar, under the docked threshold.
    setKeyboardHeight(40);
    expect(document.activeElement).toBe(composer);
    setKeyboardHeight(0);
    expect(document.activeElement).toBe(composer);
  });

  it("keeps focus when a peek brings the keyboard back, through a later close with no drag", async () => {
    renderSwipe();
    await openKeyboard();

    touch(scroller, "touchstart", 200, 300, 0);
    setKeyboardHeight(150);
    touch(scroller, "touchend", 0, 0, 16);
    setKeyboardHeight(300);
    setKeyboardHeight(40);

    expect(document.activeElement).toBe(composer);
  });

  it("keeps focus while a rotation is pending and the keyboard reads as closed", async () => {
    renderSwipe();
    await openKeyboard();

    // Mid-rotation the app's keyboard frame is for the old width, so the page falls back to
    // visualViewport, which still reports the old height.
    vi.stubGlobal("innerWidth", 844);
    vi.stubGlobal("innerHeight", 390);
    setKeyboardHeight(300);

    expect(document.activeElement).toBe(composer);
  });

  it("keeps focus while a finger holds the keyboard low, releasing it once the finger lifts", async () => {
    renderSwipe();
    await openKeyboard();

    touch(scroller, "touchstart", 200, 300, 0);
    setKeyboardHeight(40);
    expect(document.activeElement).toBe(composer);

    setKeyboardHeight(0);
    touch(scroller, "touchend", 0, 0, 16);
    expect(document.activeElement).not.toBe(composer);
  });

  it("turns native dismissal off when swipe_dismiss_keyboard turns off while mounted", async () => {
    const { rerender } = renderSwipe();
    await openKeyboard();
    expect(setInteractiveKeyboardDismiss).toHaveBeenLastCalledWith(844 - 300 - 400);

    swipeFlagOn = false;
    rerender();

    expect(setInteractiveKeyboardDismiss).toHaveBeenLastCalledWith(null);
  });

  it("sends no padding while a finger is down, then the latest once it lifts", async () => {
    renderSwipe();
    await openKeyboard();
    setInteractiveKeyboardDismiss.mockClear();

    touch(scroller, "touchstart", 200, 300, 0);
    setKeyboardHeight(200);
    expect(setInteractiveKeyboardDismiss).not.toHaveBeenCalled();

    touch(scroller, "touchend", 0, 0, 16);
    expect(setInteractiveKeyboardDismiss).toHaveBeenLastCalledWith(844 - 200 - 400);
  });

  it("turns native dismissal off when unmounted or with swipe_dismiss_keyboard off", async () => {
    const { unmount } = renderSwipe();
    unmount();
    expect(setInteractiveKeyboardDismiss).toHaveBeenLastCalledWith(null);

    setInteractiveKeyboardDismiss.mockClear();
    renderSwipe(false);
    await openKeyboard();
    expect(setInteractiveKeyboardDismiss).not.toHaveBeenCalled();
  });
});
