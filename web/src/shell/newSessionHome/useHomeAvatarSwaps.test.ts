// Guards the avatar swap timer: 3 s cadence, no work while disabled or unmounted, clean cancel.
import { act, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { otto } from "@/components/pixelAvatars/avatars/otto";
import { quill } from "@/components/pixelAvatars/avatars/quill";
import { useHomeAvatarSwaps } from "./useHomeAvatarSwaps";

const initialAvatars = [otto, quill];

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("cancels an unfinished swap when paused and preserves protected avatars when resumed", () => {
  vi.useFakeTimers({
    toFake: [
      "setInterval",
      "clearInterval",
      "requestAnimationFrame",
      "cancelAnimationFrame",
      "performance",
    ],
  });
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  const protectedIndices = { current: new Set([0]) };
  const { result, rerender, unmount } = renderHook(
    ({ enabled }) => useHomeAvatarSwaps(initialAvatars, enabled, 1, protectedIndices),
    { initialProps: { enabled: false } },
  );
  expect(vi.getTimerCount()).toBe(0);
  rerender({ enabled: true });
  act(() => vi.advanceTimersByTime(2999));
  expect(result.current.swaps).toEqual([]);
  act(() => vi.advanceTimersByTime(101));
  expect(result.current.swaps.map((swap) => swap.index)).toEqual([1]);
  rerender({ enabled: false });
  expect(vi.getTimerCount()).toBe(0);
  act(() => vi.advanceTimersByTime(5000));
  expect(result.current.swaps).toEqual([]);
  expect(result.current.avatars).toEqual(initialAvatars);
  rerender({ enabled: true });
  act(() => vi.advanceTimersByTime(3700));
  expect(result.current.avatars[0]).toBe(otto);
  expect(result.current.avatars[1].seed).not.toBe(quill.seed);
  expect(result.current.swaps).toEqual([]);
  unmount();
  expect(vi.getTimerCount()).toBe(0);
});
