import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { readPanelSizePreference } from "@/lib/panelSizePreferences";
import { resetSidebarWidthStoreForTesting, useResizableSidebar } from "./useResizableSidebar";

// useResizableSidebar keeps its width in a module-level store shared across all
// callers. resetSidebarWidthStoreForTesting resets it between tests so cases
// are independent. A 2000px viewport gives a 1000px ceiling (50vw).

const originalInnerWidth = window.innerWidth;

function setInnerWidth(px: number): void {
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: px });
}

// Simulate one keyboard step on the public handle. ArrowRight widens by 20px
// (right edge of a left panel), ArrowLeft narrows. Returns the resulting width.
function nudge(
  result: { current: ReturnType<typeof useResizableSidebar> },
  key: "ArrowRight" | "ArrowLeft",
): number {
  act(() =>
    result.current.handleProps.onKeyDown({
      key,
      preventDefault: () => {},
    } as React.KeyboardEvent),
  );
  return result.current.width;
}

// The handle element a drag presses; one per test so capture targets are stable.
let handle: HTMLElement;

// Press the handle. Pointer events cover mouse, pen and touch, so `pointerType`
// only labels the input; the hook treats them all the same.
function press(
  result: { current: ReturnType<typeof useResizableSidebar> },
  pointerId: number,
  pointerType = "mouse",
): void {
  act(() =>
    result.current.handleProps.onPointerDown({
      pointerId,
      pointerType,
      button: 0,
      preventDefault: () => {},
      currentTarget: handle,
    } as unknown as React.PointerEvent<HTMLElement>),
  );
}

// The rest of a drag reaches the hook through the document, as it does once
// the handle has captured the pointer (or has unmounted mid-drag).
function documentPointer(type: string, pointerId: number, clientX = 0, buttons = 1): void {
  const event = new Event(type, { bubbles: true });
  Object.assign(event, { pointerId, clientX, buttons });
  act(() => {
    document.dispatchEvent(event);
  });
}

// Simulate a drag: press the handle, move the pointer to clientX, release.
// For a left panel the live width tracks the pointer's distance from the
// viewport's left edge (clientX).
function dragTo(
  result: { current: ReturnType<typeof useResizableSidebar> },
  clientX: number,
  pointerType = "mouse",
): void {
  press(result, 1, pointerType);
  documentPointer("pointermove", 1, clientX);
  documentPointer("pointerup", 1, clientX, 0);
}

beforeEach(() => {
  setInnerWidth(2000);
  handle = document.createElement("div");
});

afterEach(() => {
  localStorage.clear();
  resetSidebarWidthStoreForTesting();
  setInnerWidth(originalInnerWidth);
});

describe("useResizableSidebar", () => {
  it("defaults to 320px with no saved preference", () => {
    const { result } = renderHook(() => useResizableSidebar());
    expect(result.current.width).toBe(320);
    // A pristine default is not a user choice, so nothing is persisted.
    expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();
  });

  it("widens on ArrowRight and narrows on ArrowLeft, persisting each step", () => {
    const { result } = renderHook(() => useResizableSidebar());

    expect(nudge(result, "ArrowRight")).toBe(340); // 320 + 20
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(340);

    expect(nudge(result, "ArrowLeft")).toBe(320); // back down 20
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(320);
  });

  it("exposes its width and bounds as the separator's value attributes", () => {
    const { result } = renderHook(() => useResizableSidebar());
    const separatorValues = () => {
      const {
        "aria-valuenow": now,
        "aria-valuemin": min,
        "aria-valuemax": max,
      } = result.current.handleProps;
      return { now, min, max };
    };

    expect(separatorValues()).toEqual({ now: 320, min: 220, max: 1000 });

    nudge(result, "ArrowRight");
    expect(separatorValues().now).toBe(340);

    // The ceiling follows the viewport, so the maximum is read on each render.
    setInnerWidth(1200);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(separatorValues()).toEqual({ now: 340, min: 220, max: 600 });
  });

  it("clamps between 220px and half the viewport", () => {
    const { result } = renderHook(() => useResizableSidebar());

    // Drag far past the right edge — capped at half of the 2000px viewport.
    dragTo(result, 1500);
    expect(result.current.width).toBe(1000);

    // Drag below the floor — held at 220, not 50.
    dragTo(result, 50);
    expect(result.current.width).toBe(220);
  });

  it("persists a drag and restores it after a store reset (reload)", () => {
    const { result, unmount } = renderHook(() => useResizableSidebar());

    dragTo(result, 400);
    expect(result.current.width).toBe(400);
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(400);

    unmount();
    resetSidebarWidthStoreForTesting();
    const restored = renderHook(() => useResizableSidebar());
    expect(restored.result.current.width).toBe(400);
    restored.unmount();
  });

  it("resizes from a touch drag and ignores a second finger", () => {
    const { result } = renderHook(() => useResizableSidebar());

    press(result, 1, "touch");
    expect(result.current.resizing).toBe(true);
    // A second finger neither takes over the drag nor ends it.
    press(result, 2, "touch");
    documentPointer("pointermove", 2, 600);
    documentPointer("pointerup", 2, 600, 0);
    documentPointer("pointermove", 1, 420);
    expect(result.current.width).toBe(420);
    expect(result.current.resizing).toBe(true);

    // The system taking the touch away (pointercancel) still keeps the width shown.
    documentPointer("pointercancel", 1, 420);
    expect(result.current.resizing).toBe(false);
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(420);
  });

  it("ends the drag when the handle loses capture, as when it unmounts, and drags again", () => {
    const { result } = renderHook(() => useResizableSidebar({ onCollapse: vi.fn() }));

    press(result, 1, "mouse");
    expect(document.body.style.userSelect).toBe("none");
    documentPointer("pointermove", 1, 100);
    documentPointer("lostpointercapture", 1, 100);

    expect(result.current.resizing).toBe(false);
    expect(result.current.width).toBe(220);
    expect(document.body.style.userSelect).toBe("");
    expect(document.body.style.cursor).toBe("");
    // A later move without a drag changes nothing; a new drag starts normally.
    documentPointer("pointermove", 1, 400);
    expect(result.current.width).toBe(220);
    dragTo(result, 400, "touch");
    expect(result.current.width).toBe(400);
  });

  it("ends a mouse drag whose release never reached the page", () => {
    const { result } = renderHook(() => useResizableSidebar());

    press(result, 1, "mouse");
    documentPointer("pointermove", 1, 400);
    // Moving with no button held: the release happened outside the page.
    documentPointer("pointermove", 1, 600, 0);

    expect(result.current.resizing).toBe(false);
    expect(result.current.width).toBe(400);
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(400);
  });

  it("stops following the pointer when it unmounts mid-drag", () => {
    const { result, unmount } = renderHook(() => useResizableSidebar());

    press(result, 1, "touch");
    unmount();

    expect(document.body.style.userSelect).toBe("");
    const restored = renderHook(() => useResizableSidebar());
    documentPointer("pointermove", 1, 500);
    expect(restored.result.current.width).toBe(320);
    restored.unmount();
  });

  it("collapses when dragged far enough below the floor, keeping the starting width", () => {
    const onCollapse = vi.fn();
    const { result } = renderHook(() => useResizableSidebar({ onCollapse }));
    // Start from a width the user chose, not the default.
    dragTo(result, 380, "touch");

    press(result, 1, "touch");
    // Below the floor the live width follows the finger toward the collapse.
    documentPointer("pointermove", 1, 120);
    expect(result.current.width).toBe(120);
    documentPointer("pointerup", 1, 120, 0);

    expect(onCollapse).toHaveBeenCalledOnce();
    expect(result.current.width).toBe(380);
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(380);
  });

  it("springs back to the floor without collapsing on a short or cancelled drag below it", () => {
    const onCollapse = vi.fn();
    const { result } = renderHook(() => useResizableSidebar({ onCollapse }));

    // Released above the collapse point: held at the 220px floor.
    dragTo(result, 200, "touch");
    expect(result.current.width).toBe(220);

    // Past the collapse point, but the system takes the touch away.
    press(result, 2, "touch");
    documentPointer("pointermove", 2, 40);
    documentPointer("pointercancel", 2, 40);

    expect(onCollapse).not.toHaveBeenCalled();
    expect(result.current.width).toBe(220);
  });

  it("clamps down on viewport shrink and springs back to the saved width on widen", () => {
    const { result } = renderHook(() => useResizableSidebar());

    // Establish a 900px preference (under the 1000px ceiling at 2000px).
    dragTo(result, 900);
    expect(result.current.width).toBe(900);
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(900);

    // Shrink the viewport: ceiling = 700*0.5 = 350. Live width clamps down to
    // 350 but the saved 900 preference is untouched.
    setInnerWidth(700);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.width).toBe(350);
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(900);

    // Widen again: re-derives from the preference, restoring 900 in-session.
    setInnerWidth(2000);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.width).toBe(900);
  });
});
