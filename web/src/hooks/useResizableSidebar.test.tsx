import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { readPanelSizePreference } from "@/lib/panelSizePreferences";
import { mockMatchMedia, setInnerWidth } from "./resizeHookTestHelpers";
import { resetSidebarWidthStoreForTesting, useResizableSidebar } from "./useResizableSidebar";

// useResizableSidebar keeps its width in a module-level store shared across all
// callers. resetSidebarWidthStoreForTesting resets it between tests so cases
// are independent. A 2000px viewport gives a 1000px ceiling (50vw).

const originalInnerWidth = window.innerWidth;
const originalMatchMedia = window.matchMedia;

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

function createHandle() {
  const handle = document.createElement("div");
  handle.dataset.testResizeHandle = "true";
  document.body.appendChild(handle);
  const capturedPointers = new Set<number>();
  handle.setPointerCapture = vi.fn((pointerId: number) => capturedPointers.add(pointerId));
  handle.hasPointerCapture = vi.fn((pointerId: number) => capturedPointers.has(pointerId));
  handle.releasePointerCapture = vi.fn((pointerId: number) => capturedPointers.delete(pointerId));
  return handle;
}

function pointerEvent(
  handle: HTMLDivElement,
  overrides: Partial<{
    pointerId: number;
    pointerType: string;
    button: number;
    buttons: number;
    clientX: number;
  }> = {},
): React.PointerEvent<HTMLElement> {
  return {
    pointerId: 1,
    pointerType: "touch",
    button: 0,
    // The primary button stays held through a drag.
    buttons: 1,
    clientX: 0,
    currentTarget: handle,
    preventDefault: () => {},
    ...overrides,
  } as unknown as React.PointerEvent<HTMLElement>;
}

function documentPointerEvent(
  type: "pointerup" | "pointercancel",
  pointerId: number,
): PointerEvent {
  const event = new Event(type) as PointerEvent;
  Object.defineProperty(event, "pointerId", { value: pointerId });
  return event;
}

function startDrag(
  result: { current: ReturnType<typeof useResizableSidebar> },
  handle: HTMLDivElement,
  overrides: Parameters<typeof pointerEvent>[1] = {},
): void {
  act(() => result.current.handleProps.onPointerDown(pointerEvent(handle, overrides)));
}

// Simulate a drag: press the handle, move the captured pointer, then release.
// For a left panel the live width tracks the cursor's distance from the
// viewport's left edge (clientX).
function dragTo(
  result: { current: ReturnType<typeof useResizableSidebar> },
  clientX: number,
): void {
  const handle = createHandle();
  startDrag(result, handle);
  act(() => result.current.handleProps.onPointerMove(pointerEvent(handle, { clientX })));
  act(() => result.current.handleProps.onPointerUp(pointerEvent(handle)));
}

// The handle element a drag presses; one per test so capture targets are stable.
let pressedHandle: HTMLDivElement;

// Press the handle. Pointer events cover mouse, pen and touch, so `pointerType`
// only labels the input; the hook treats them all the same.
function press(
  result: { current: ReturnType<typeof useResizableSidebar> },
  pointerId: number,
  pointerType = "mouse",
): void {
  startDrag(result, pressedHandle, { pointerId, pointerType });
}

const capturedPointerHandlers = {
  pointermove: "onPointerMove",
  pointerup: "onPointerUp",
  pointercancel: "onPointerCancel",
  lostpointercapture: "onLostPointerCapture",
} as const;

// The rest of a drag reaches the hook at the handle, which captured the pointer
// on press. `buttons: 0` is a move with no button held.
function capturedPointer(
  result: { current: ReturnType<typeof useResizableSidebar> },
  type: keyof typeof capturedPointerHandlers,
  pointerId: number,
  clientX = 0,
  buttons = 1,
): void {
  act(() =>
    result.current.handleProps[capturedPointerHandlers[type]](
      pointerEvent(pressedHandle, { pointerId, clientX, buttons }),
    ),
  );
}

beforeEach(() => {
  setInnerWidth(2000);
  pressedHandle = createHandle();
});

afterEach(() => {
  document.querySelectorAll("[data-test-resize-handle]").forEach((handle) => handle.remove());
  localStorage.clear();
  resetSidebarWidthStoreForTesting();
  setInnerWidth(originalInnerWidth);
  window.matchMedia = originalMatchMedia;
});

describe("useResizableSidebar", () => {
  it("defaults to 320px with no saved preference", () => {
    const { result } = renderHook(() => useResizableSidebar());
    expect(result.current.width).toBe(320);
    // A pristine default is not a user choice, so nothing is persisted.
    expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();
  });

  it("exposes separator value semantics that track keyboard resizing", () => {
    const { result } = renderHook(() => useResizableSidebar());

    expect(result.current.handleProps).toMatchObject({
      role: "separator",
      "aria-valuenow": 320,
      "aria-valuemin": 220,
      "aria-valuemax": 1000,
    });

    expect(nudge(result, "ArrowRight")).toBe(340);
    expect(result.current.handleProps["aria-valuenow"]).toBe(340);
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

  it("measures an RTL drag from the viewport's right edge", () => {
    setInnerWidth(1440);
    const { result } = renderHook(() => useResizableSidebar());
    const handle = createHandle();
    handle.dir = "rtl";

    startDrag(result, handle);
    act(() => result.current.handleProps.onPointerMove(pointerEvent(handle, { clientX: 1120 })));

    expect(result.current.width).toBe(320);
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
    capturedPointer(result, "pointermove", 2, 600);
    capturedPointer(result, "pointerup", 2, 600, 0);
    capturedPointer(result, "pointermove", 1, 420);
    expect(result.current.width).toBe(420);
    expect(result.current.resizing).toBe(true);

    // The system taking the touch away (pointercancel) cancels the drag, which
    // restores the width it started from without persisting.
    capturedPointer(result, "pointercancel", 1, 420);
    expect(result.current.resizing).toBe(false);
    expect(result.current.width).toBe(320);
    expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();
  });

  it("ends the drag when the handle loses capture, as when it unmounts, and drags again", () => {
    const { result } = renderHook(() => useResizableSidebar({ onCollapse: vi.fn() }));

    press(result, 1, "mouse");
    expect(document.body.style.userSelect).toBe("none");
    capturedPointer(result, "pointermove", 1, 100);
    capturedPointer(result, "lostpointercapture", 1, 100);

    expect(result.current.resizing).toBe(false);
    // Lost capture cancels the drag, so the width rolls back to its start.
    expect(result.current.width).toBe(320);
    expect(document.body.style.userSelect).toBe("");
    expect(document.body.style.cursor).toBe("");
    // A later move without a drag changes nothing; a new drag starts normally.
    capturedPointer(result, "pointermove", 1, 400);
    expect(result.current.width).toBe(320);
    dragTo(result, 400);
    expect(result.current.width).toBe(400);
  });

  it("ends a mouse drag whose release never reached the page", () => {
    const { result } = renderHook(() => useResizableSidebar());

    press(result, 1, "mouse");
    capturedPointer(result, "pointermove", 1, 400);
    // Moving with no button held: the release happened outside the page.
    capturedPointer(result, "pointermove", 1, 600, 0);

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
    capturedPointer(restored.result, "pointermove", 1, 500);
    expect(restored.result.current.width).toBe(320);
    restored.unmount();
  });

  it("collapses when dragged far enough below the floor, keeping the starting width", () => {
    const onCollapse = vi.fn();
    const { result } = renderHook(() => useResizableSidebar({ onCollapse }));
    // Start from a width the user chose, not the default.
    dragTo(result, 380);

    press(result, 1, "touch");
    // Below the floor the live width follows the finger toward the collapse.
    capturedPointer(result, "pointermove", 1, 120);
    expect(result.current.width).toBe(120);
    capturedPointer(result, "pointerup", 1, 120, 0);

    expect(onCollapse).toHaveBeenCalledOnce();
    expect(result.current.width).toBe(380);
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(380);
  });

  it("springs back to the floor without collapsing on a short or cancelled drag below it", () => {
    const onCollapse = vi.fn();
    const { result } = renderHook(() => useResizableSidebar({ onCollapse }));

    // Released above the collapse point: held at the 220px floor.
    dragTo(result, 200);
    expect(result.current.width).toBe(220);

    // Past the collapse point, but the system takes the touch away.
    press(result, 2, "touch");
    capturedPointer(result, "pointermove", 2, 40);
    capturedPointer(result, "pointercancel", 2, 40);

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

  it("refreshes aria maximum when viewport resizes leave the width unchanged", () => {
    const { result } = renderHook(() => useResizableSidebar());
    expect(result.current.width).toBe(320);
    expect(result.current.handleProps["aria-valuemax"]).toBe(1000);

    setInnerWidth(1800);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.width).toBe(320);
    expect(result.current.handleProps["aria-valuemax"]).toBe(900);

    setInnerWidth(1600);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.width).toBe(320);
    expect(result.current.handleProps["aria-valuemax"]).toBe(800);
  });

  it("captures pointer drags on the handle and exposes touch-safe affordances", () => {
    const { result } = renderHook(() => useResizableSidebar());
    const handle = createHandle();

    startDrag(result, handle, { pointerId: 7 });
    expect(handle.setPointerCapture).toHaveBeenCalledWith(7);
    expect(document.body.style.cursor).toBe("col-resize");
    expect(document.body.style.userSelect).toBe("none");
    expect(result.current.handleProps.style).toEqual({
      touchAction: "none",
      boxSizing: "content-box",
      paddingInlineStart: 5,
      paddingInlineEnd: 11,
      insetInlineEnd: -11,
      backgroundClip: "content-box",
    });

    // `insetInlineEnd` overrides the class's `right: 0`, so the box spans
    // [seam − INWARD_SLIVER − inset, seam + OUTWARD_SLIVER + inset] with the 4px
    // strip flush at the seam, clear of the rows' hover kebab.
    const style = result.current.handleProps.style;
    const paintedStripPx = 4;
    const outwardReach = -Number(style.insetInlineEnd);
    const boxWidth =
      Number(style.paddingInlineStart) + paintedStripPx + Number(style.paddingInlineEnd);
    const inwardReach = boxWidth - outwardReach;
    expect(outwardReach).toBe(11); // OUTWARD_SLIVER (10) + fine inset (1)
    expect(inwardReach).toBe(9); // INWARD_SLIVER (8) + fine inset (1)
    // Strip right edge = box right − end padding = seam exactly.
    expect(outwardReach - Number(style.paddingInlineEnd)).toBe(0);
    expect(style.marginInlineStart).toBeUndefined();
    expect(style.marginInlineEnd).toBeUndefined();

    act(() =>
      result.current.handleProps.onPointerMove(
        pointerEvent(handle, { pointerId: 7, clientX: 480 }),
      ),
    );
    expect(result.current.width).toBe(480);
    act(() => result.current.handleProps.onPointerUp(pointerEvent(handle, { pointerId: 7 })));

    expect(readPanelSizePreference("sidebarWidthPx")).toBe(480);
    expect(handle.releasePointerCapture).toHaveBeenCalledWith(7);
    expect(document.body.style.cursor).toBe("");
    expect(document.body.style.userSelect).toBe("");
  });

  it("reacts to an attached coarse pointer with asymmetric hit padding", () => {
    let coarse = false;
    const listeners = new Set<() => void>();
    const query = {
      get matches() {
        return coarse;
      },
      media: "(any-pointer: coarse)",
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn((_type: string, listener: () => void) => listeners.add(listener)),
      removeEventListener: vi.fn((_type: string, listener: () => void) =>
        listeners.delete(listener),
      ),
      dispatchEvent: vi.fn(() => false),
    } as MediaQueryList;
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((media) =>
      media === "(any-pointer: coarse)"
        ? query
        : ({
            matches: false,
            media,
            addEventListener: vi.fn(),
            removeEventListener: vi.fn(),
          } as unknown as MediaQueryList),
    );
    const { result, unmount } = renderHook(() => useResizableSidebar());

    expect(result.current.handleProps.style.paddingInlineStart).toBe(5);
    expect(result.current.handleProps.style.paddingInlineEnd).toBe(11);
    expect(result.current.handleProps.style.insetInlineEnd).toBe(-11);

    coarse = true;
    act(() => listeners.forEach((listener) => listener()));
    expect(result.current.handleProps.style.paddingInlineStart).toBe(6);
    expect(result.current.handleProps.style.paddingInlineEnd).toBe(12);
    expect(result.current.handleProps.style.insetInlineEnd).toBe(-12);

    unmount();
    expect(query.removeEventListener).toHaveBeenCalledWith("change", expect.any(Function));
    matchMedia.mockRestore();
  });

  it("stays idle when pointer capture throws", () => {
    const { result } = renderHook(() => useResizableSidebar());
    const handle = createHandle();
    handle.setPointerCapture = vi.fn(() => {
      throw new DOMException("capture failed");
    });
    const preventDefault = vi.fn();

    act(() =>
      result.current.handleProps.onPointerDown({
        ...pointerEvent(handle),
        preventDefault,
      } as React.PointerEvent<HTMLElement>),
    );

    expect(preventDefault).not.toHaveBeenCalled();
    expect(document.body.style.cursor).toBe("");
    expect(document.body.style.userSelect).toBe("");
    act(() => result.current.handleProps.onPointerMove(pointerEvent(handle, { clientX: 500 })));
    expect(result.current.width).toBe(320);
  });

  it("ignores concurrent pointers until the captured pointer ends", () => {
    const { result } = renderHook(() => useResizableSidebar());
    const handle = createHandle();

    startDrag(result, handle, { pointerId: 1 });
    startDrag(result, handle, { pointerId: 2 });
    expect(handle.setPointerCapture).toHaveBeenCalledTimes(1);

    act(() =>
      result.current.handleProps.onPointerMove(
        pointerEvent(handle, { pointerId: 2, clientX: 700 }),
      ),
    );
    expect(result.current.width).toBe(320);
    act(() =>
      result.current.handleProps.onPointerMove(
        pointerEvent(handle, { pointerId: 1, clientX: 450 }),
      ),
    );
    expect(result.current.width).toBe(450);
  });

  it("does not start a drag from a pen barrel button", () => {
    const { result } = renderHook(() => useResizableSidebar());
    const handle = createHandle();

    startDrag(result, handle, { pointerType: "pen", button: 2 });
    expect(handle.setPointerCapture).not.toHaveBeenCalled();
    expect(document.body.style.cursor).toBe("");

    act(() => result.current.handleProps.onPointerMove(pointerEvent(handle, { clientX: 500 })));
    expect(result.current.width).toBe(320);
  });

  it.each(["onPointerCancel", "onLostPointerCapture"] as const)(
    "restores the pre-drag width without persisting on %s",
    (abortHandler) => {
      const { result } = renderHook(() => useResizableSidebar());
      const handle = createHandle();

      startDrag(result, handle, { pointerId: 3 });
      act(() =>
        result.current.handleProps.onPointerMove(
          pointerEvent(handle, { pointerId: 3, clientX: 500 }),
        ),
      );
      expect(result.current.width).toBe(500);

      act(() => result.current.handleProps[abortHandler](pointerEvent(handle, { pointerId: 3 })));
      expect(result.current.width).toBe(320);
      expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();
      expect(document.body.style.cursor).toBe("");
      expect(document.body.style.userSelect).toBe("");
    },
  );

  it("cancels a drag with restore when the viewport crosses below the md breakpoint", () => {
    // A touch/pen drag started at desktop width must not survive the layout
    // flip to mobile: the handle hides but capture would persist, and release
    // would write an unintended width.
    // md (desktop layout) is `(min-width: 1181px)`; crossings arrive on the
    // mobile `(max-width: 1180.98px)` query useIsMobileViewport subscribes to.
    const mm = mockMatchMedia({ "(min-width: 1181px)": true });
    const { result, unmount } = renderHook(() => useResizableSidebar());
    const handle = createHandle();

    startDrag(result, handle, { pointerId: 5 });
    act(() =>
      result.current.handleProps.onPointerMove(
        pointerEvent(handle, { pointerId: 5, clientX: 600 }),
      ),
    );
    expect(result.current.width).toBe(600);
    expect(document.body.style.cursor).toBe("col-resize");

    act(() => {
      mm.fire("(min-width: 1181px)", false);
      mm.fire("(max-width: 1180.98px)", true);
    });

    expect(result.current.width).toBe(320);
    expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();
    expect(document.body.style.cursor).toBe("");

    // A stray release from the dead drag must not commit anything.
    act(() => result.current.handleProps.onPointerUp(pointerEvent(handle, { pointerId: 5 })));
    expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();
    unmount();
  });

  it("restores the persisted width when Escape cancels a drag", () => {
    const { result } = renderHook(() => useResizableSidebar());
    dragTo(result, 500);
    expect(result.current.width).toBe(500);
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(500);

    const handle = createHandle();
    startDrag(result, handle, { pointerId: 4 });
    act(() =>
      result.current.handleProps.onPointerMove(
        pointerEvent(handle, { pointerId: 4, clientX: 700 }),
      ),
    );
    expect(result.current.width).toBe(700);

    act(() => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    });
    expect(result.current.width).toBe(500);
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(500);
  });

  it("restores the pre-drag width without persisting on unmount", () => {
    const { result, unmount } = renderHook(() => useResizableSidebar());
    const handle = createHandle();

    startDrag(result, handle, { pointerId: 9 });
    act(() =>
      result.current.handleProps.onPointerMove(
        pointerEvent(handle, { pointerId: 9, clientX: 560 }),
      ),
    );
    expect(result.current.width).toBe(560);

    unmount();
    expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();
    expect(document.body.style.cursor).toBe("");
    expect(document.body.style.userSelect).toBe("");

    const remounted = renderHook(() => useResizableSidebar());
    expect(remounted.result.current.width).toBe(320);
    remounted.unmount();
  });

  it("aborts when the handle unmounts mid-drag and allows the next drag", async () => {
    const { result } = renderHook(() => useResizableSidebar());
    const firstHandle = createHandle();

    startDrag(result, firstHandle, { pointerId: 11 });
    expect(document.body.style.cursor).toBe("col-resize");
    firstHandle.remove();

    await waitFor(() => expect(document.body.style.cursor).toBe(""));
    expect(document.body.style.userSelect).toBe("");
    expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();

    const nextHandle = createHandle();
    startDrag(result, nextHandle, { pointerId: 12 });
    expect(nextHandle.setPointerCapture).toHaveBeenCalledWith(12);
    expect(document.body.style.cursor).toBe("col-resize");
    act(() =>
      result.current.handleProps.onPointerCancel(pointerEvent(nextHandle, { pointerId: 12 })),
    );
  });

  it("uses document fallbacks when the captured handle misses the terminal event", () => {
    const { result } = renderHook(() => useResizableSidebar());
    const handle = createHandle();

    startDrag(result, handle, { pointerId: 13 });
    act(() =>
      result.current.handleProps.onPointerMove(
        pointerEvent(handle, { pointerId: 13, clientX: 620 }),
      ),
    );
    act(() => document.dispatchEvent(documentPointerEvent("pointerup", 13)));

    expect(readPanelSizePreference("sidebarWidthPx")).toBe(620);
    expect(document.body.style.cursor).toBe("");
  });
});
