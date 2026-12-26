// Row rests that ask the catalog to read a row, and none while it is off or the tab is hidden.

import { renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useRowHoverHandlers } from "./useRowHoverCue";

const URL = "https://github.com/example-org/example-repo/pull/7";

/** A pointer event over an element inside the row for `url`. */
function over(url: string | null) {
  const row = document.createElement("div");
  if (url) row.setAttribute("data-pull-request-row", url);
  const inner = document.createElement("span");
  row.append(inner);
  return { pointerType: "mouse", target: inner };
}

/** The document's visibility, with the event the browser fires for a change. */
function setVisibility(state: "hidden" | "visible") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
  document.dispatchEvent(new Event("visibilitychange"));
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  setVisibility("visible");
  vi.useRealTimers();
});

describe("useRowHoverHandlers", () => {
  it("asks for a row the pointer rests on for 300 ms, once", () => {
    const hoverRow = vi.fn();
    const { result } = renderHook(() => useRowHoverHandlers(hoverRow));

    result.current.onPointerOver(over(URL));
    vi.advanceTimersByTime(299);
    expect(hoverRow).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    result.current.onPointerOver(over(URL));
    vi.advanceTimersByTime(300);

    expect(hoverRow).toHaveBeenCalledTimes(1);
    expect(hoverRow).toHaveBeenCalledWith(URL);
  });

  it("asks for nothing for a pointer that passes over a row, or a touch", () => {
    const hoverRow = vi.fn();
    const { result } = renderHook(() => useRowHoverHandlers(hoverRow));

    result.current.onPointerOver(over(URL));
    vi.advanceTimersByTime(150);
    result.current.onPointerLeave();
    result.current.onPointerOver({ ...over(URL), pointerType: "touch" });
    vi.advanceTimersByTime(300);

    expect(hoverRow).not.toHaveBeenCalled();
  });

  it("ends a rest under its delay when the tab is hidden, though it's shown again in time", () => {
    const hoverRow = vi.fn();
    const { result } = renderHook(() => useRowHoverHandlers(hoverRow));

    result.current.onPointerOver(over(URL));
    vi.advanceTimersByTime(100);
    setVisibility("hidden");
    setVisibility("visible");
    vi.advanceTimersByTime(1000);
    expect(hoverRow).not.toHaveBeenCalled();

    // A new rest asks again.
    result.current.onPointerLeave();
    result.current.onPointerOver(over(URL));
    vi.advanceTimersByTime(300);
    expect(hoverRow).toHaveBeenCalledWith(URL);
  });

  it("keeps the rest across renders", () => {
    const hoverRow = vi.fn();
    const { result, rerender } = renderHook(() => useRowHoverHandlers(hoverRow));

    result.current.onPointerOver(over(URL));
    rerender();
    result.current.onPointerOver(over(URL));
    vi.advanceTimersByTime(300);

    expect(hoverRow).toHaveBeenCalledTimes(1);
  });
});

describe("useRowHoverHandlers, with the catalog off or the list inactive", () => {
  it("gives only the pointer's handlers, which start no timer", () => {
    const { result } = renderHook(() => useRowHoverHandlers(null));

    expect(result.current.onFocus).toBeUndefined();
    expect(result.current.onBlur).toBeUndefined();
    result.current.onPointerOver(over(URL));
    expect(vi.getTimerCount()).toBe(0);
  });

  it("starts no rest for a pointer already on a row when the catalog turns on in a hidden tab", () => {
    const hoverRow = vi.fn();
    const { result, rerender } = renderHook(({ cue }) => useRowHoverHandlers(cue), {
      initialProps: { cue: null as ((url: string) => void) | null },
    });
    result.current.onPointerOver(over(URL));
    setVisibility("hidden");

    rerender({ cue: hoverRow });
    vi.advanceTimersByTime(100);
    setVisibility("visible");
    vi.advanceTimersByTime(1000);

    expect(hoverRow).not.toHaveBeenCalled();
  });

  it("asks for the row the pointer already rests on once the catalog starts serving the list", () => {
    const hoverRow = vi.fn();
    const { result, rerender } = renderHook(({ cue }) => useRowHoverHandlers(cue), {
      initialProps: { cue: null as ((url: string) => void) | null },
    });
    result.current.onPointerOver(over(URL));

    rerender({ cue: hoverRow });
    vi.advanceTimersByTime(299);
    expect(hoverRow).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(hoverRow).toHaveBeenCalledWith(URL);
  });

  it("ends a rest under its delay when the catalog turns off or the list goes inactive", () => {
    const hoverRow = vi.fn();
    const { result, rerender } = renderHook(({ cue }) => useRowHoverHandlers(cue), {
      initialProps: { cue: hoverRow as ((url: string) => void) | null },
    });
    result.current.onPointerOver(over(URL));

    rerender({ cue: null });
    vi.advanceTimersByTime(300);

    expect(hoverRow).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });
});
