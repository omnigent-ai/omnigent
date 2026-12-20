import { cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { stubIOSKeyboard } from "@/test/iosKeyboard";

import {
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
function path(target: Element, points: Array<[number, number]>) {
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

async function openKeyboard() {
  composer.focus();
  setKeyboardHeight(300);
  await settleFocus();
}

describe("useSwipeDownDismissesKeyboard", () => {
  it("hides the keyboard on a downward swipe without scrolling the transcript", async () => {
    renderHook(() => useSwipeDownDismissesKeyboard(scroller));
    await openKeyboard();

    const moves = drag(scroller, { dy: 60 });

    expect(document.activeElement).not.toBe(composer);
    expect(moves.every((move) => move.defaultPrevented)).toBe(true);
  });

  it("leaves upward and sideways drags to scrolling and the sidebar swipe", async () => {
    renderHook(() => useSwipeDownDismissesKeyboard(scroller));
    await openKeyboard();

    const upward = drag(scroller, { dy: -60 });
    const sideways = drag(scroller, { dx: 80, dy: 20 });

    expect(document.activeElement).toBe(composer);
    expect([...upward, ...sideways].some((move) => move.defaultPrevented)).toBe(false);
  });

  it("lets a diagonal drag about 35° off vertical scroll", async () => {
    renderHook(() => useSwipeDownDismissesKeyboard(scroller));
    await openKeyboard();

    const moves = drag(scroller, { dx: 42, dy: 60 });

    expect(prevented(moves)).toBe(false);
    expect(document.activeElement).toBe(composer);
  });

  it("waits past landing jitter before classifying, so a following upward drag scrolls", async () => {
    renderHook(() => useSwipeDownDismissesKeyboard(scroller));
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
    renderHook(() => useSwipeDownDismissesKeyboard(scroller));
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
    renderHook(() => useSwipeDownDismissesKeyboard(scroller));
    cardAnswer.focus();
    setKeyboardHeight(300);
    await settleFocus();

    const inFocused = drag(cardAnswer, { dy: 60 });
    const inOtherField = drag(cardInput, { dy: 60 });

    expect(prevented([...inFocused, ...inOtherField])).toBe(false);
    expect(document.activeElement).toBe(cardAnswer);
  });

  it("ignores swipes from the left edge and after a long press", async () => {
    renderHook(() => useSwipeDownDismissesKeyboard(scroller));
    await openKeyboard();

    const fromEdge = drag(scroller, { x: 10, dy: 60 });
    const afterHold = drag(scroller, { dy: 60, holdMs: 400 });

    expect(document.activeElement).toBe(composer);
    expect([...fromEdge, ...afterHold].some((move) => move.defaultPrevented)).toBe(false);
  });

  it("does nothing without a focused field or a docked keyboard", async () => {
    renderHook(() => useSwipeDownDismissesKeyboard(scroller));
    expect(drag(scroller, { dy: 60 }).some((move) => move.defaultPrevented)).toBe(false);

    // A hardware keyboard focuses the field without docking the on-screen keyboard.
    composer.focus();
    await settleFocus();
    expect(drag(scroller, { dy: 60 }).some((move) => move.defaultPrevented)).toBe(false);
    expect(document.activeElement).toBe(composer);
  });

  it("detaches once the keyboard closes and on unmount", async () => {
    const { unmount } = renderHook(() => useSwipeDownDismissesKeyboard(scroller));
    await openKeyboard();
    drag(scroller, { dy: 60 });
    setKeyboardHeight(0);
    await settleFocus();

    expect(drag(scroller, { dy: 60 }).some((move) => move.defaultPrevented)).toBe(false);

    await openKeyboard();
    unmount();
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
    renderHook(() => useSwipeDownDismissesKeyboard(scroller));
    composer.focus();
    await settleFocus();

    const moves = drag(scroller, { dy: 60 });

    expect(document.activeElement).not.toBe(composer);
    expect(moves.every((move) => move.defaultPrevented)).toBe(true);
  });
});
