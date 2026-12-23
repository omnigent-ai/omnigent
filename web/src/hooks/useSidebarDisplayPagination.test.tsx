import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useSidebarDisplayPagination } from "./useSidebarDisplayPagination";

afterEach(cleanup);
const rows = Array.from({ length: 100 }, (_, i) => i);

it("reveals retained rows before paging the backend, even when the backend is exhausted", () => {
  const fetch = vi.fn();
  const { result } = renderHook(() =>
    useSidebarDisplayPagination(rows, "shared", 30, false, fetch),
  );
  expect(result.current.rows).toHaveLength(30);
  expect(result.current.maxAutoLoads).toBe(0);
  act(() => result.current.loadMore());
  expect(result.current.rows).toHaveLength(60);
  act(() => result.current.loadMore());
  expect(result.current.rows).toHaveLength(90);
  act(() => result.current.loadMore());
  expect(result.current.rows).toHaveLength(100);
  expect(result.current.hasMore).toBe(false);
  expect(fetch).not.toHaveBeenCalled();
});

it("requests one backend page when the visible cache is exhausted and keeps the window during refresh", async () => {
  const fetch = vi.fn().mockResolvedValue(undefined);
  const { result, rerender } = renderHook(
    ({ data }) => useSidebarDisplayPagination(data, "shared", 30, true, fetch),
    { initialProps: { data: rows.slice(0, 30) } },
  );
  await act(async () => result.current.loadMore());
  expect(fetch).toHaveBeenCalledTimes(1);
  rerender({ data: rows.slice(0, 60) });
  expect(result.current.rows).toHaveLength(60);
  // Refresh may grow/reorder the underlying cache without revealing extra rows.
  rerender({ data: [...rows].reverse() });
  expect(result.current.rows).toHaveLength(60);
  expect(result.current.rows[0]).toBe(99);
  expect(result.current.hasMore).toBe(true);
});

it("resets on view entry and runtime page-size changes", () => {
  const fetch = vi.fn();
  const { result, rerender } = renderHook(
    ({ scope, size }) => useSidebarDisplayPagination(rows, scope, size, false, fetch),
    { initialProps: { scope: "shared", size: 30 } },
  );
  act(() => result.current.loadMore());
  expect(result.current.rows).toHaveLength(60);
  rerender({ scope: "mine", size: 30 });
  expect(result.current.rows).toHaveLength(30);
  rerender({ scope: "shared", size: 30 });
  expect(result.current.rows).toHaveLength(30);
  rerender({ scope: "shared", size: 10 });
  expect(result.current.rows).toHaveLength(10);
});

it("grows by whole pages to list the reveal row and keeps that window", () => {
  const fetch = vi.fn();
  const { result, rerender } = renderHook(
    ({ scope, reveal }) => useSidebarDisplayPagination(rows, scope, 5, false, fetch, reveal),
    { initialProps: { scope: "project", reveal: 3 } },
  );
  expect(result.current.rows).toHaveLength(5);
  rerender({ scope: "project", reveal: 12 });
  expect(result.current.rows).toHaveLength(15);
  // The window holds once the reveal row moves back up or goes away.
  rerender({ scope: "project", reveal: -1 });
  expect(result.current.rows).toHaveLength(15);
  act(() => result.current.loadMore());
  expect(result.current.rows).toHaveLength(20);
  // A new scope starts from one page plus whatever its reveal row needs.
  rerender({ scope: "other", reveal: 7 });
  expect(result.current.rows).toHaveLength(10);
});

it("pages by listed rows, keeping unlisted rows with the listed row before them", () => {
  const fetch = vi.fn();
  // Rows 2-4 and 7-8 are unlisted, as a collapsed family's nested members are.
  const isListed = (row: number) => ![2, 3, 4, 7, 8].includes(row);
  const familyRows = rows.slice(0, 9);
  const { result, rerender } = renderHook(
    ({ listed }) => useSidebarDisplayPagination(familyRows, "project", 2, false, fetch, -1, listed),
    { initialProps: { listed: isListed } },
  );
  expect(result.current.rows).toEqual([0, 1, 2, 3, 4]);
  expect(result.current.hasMore).toBe(true);
  act(() => result.current.loadMore());
  // The last listed row brings its unlisted rows, so nothing is left behind Show more.
  expect(result.current.rows).toEqual(familyRows);
  expect(result.current.hasMore).toBe(false);
  // Expanding and re-collapsing the family keeps both pages already shown.
  rerender({ listed: () => true });
  expect(result.current.rows).toEqual([0, 1, 2, 3]);
  rerender({ listed: isListed });
  expect(result.current.rows).toEqual(familyRows);

  // An unlisted reveal row grows the window to list the row it follows.
  const revealed = renderHook(() =>
    useSidebarDisplayPagination(familyRows, "project", 1, false, fetch, 3, isListed),
  );
  expect(revealed.result.current.rows).toEqual([0, 1, 2, 3, 4]);

  // Trailing unlisted rows are not cached listed rows, so Show more fetches; fetched
  // unlisted rows join the listed row before them without using the page.
  const fetchPage = vi.fn();
  const paged = renderHook(
    ({ data }) => useSidebarDisplayPagination(data, "project", 2, true, fetchPage, -1, isListed),
    { initialProps: { data: rows.slice(0, 4) } },
  );
  expect(paged.result.current.rows).toEqual([0, 1, 2, 3]);
  act(() => paged.result.current.loadMore());
  expect(fetchPage).toHaveBeenCalledTimes(1);
  paged.rerender({ data: rows.slice(0, 11) });
  expect(paged.result.current.rows).toEqual(familyRows);
  expect(paged.result.current.hasMore).toBe(true);
  act(() => paged.result.current.loadMore());
  expect(fetchPage).toHaveBeenCalledTimes(1);
  expect(paged.result.current.rows).toEqual(rows.slice(0, 11));
});

it.each([undefined, false, 0, -1, 1.5, Infinity] as const)(
  "preserves existing pagination for %s",
  (size) => {
    const fetch = vi.fn();
    const { result } = renderHook(() =>
      useSidebarDisplayPagination(rows, "all", size, true, fetch),
    );
    expect(result.current.rows).toBe(rows);
    expect(result.current.maxAutoLoads).toBeUndefined();
    act(() => result.current.loadMore());
    expect(fetch).toHaveBeenCalledTimes(1);
  },
);

it("shows less back to the fewest pages that list the reveal row", () => {
  const fetch = vi.fn();
  const { result, rerender } = renderHook(
    ({ reveal }) => useSidebarDisplayPagination(rows, "project", 5, false, fetch, reveal),
    { initialProps: { reveal: -1 } },
  );
  expect(result.current.canShowLess).toBe(false);
  act(() => result.current.loadMore());
  act(() => result.current.loadMore());
  expect(result.current.rows).toHaveLength(15);
  expect(result.current.canShowLess).toBe(true);
  act(() => result.current.showLess());
  expect(result.current.rows).toHaveLength(5);
  expect(result.current.canShowLess).toBe(false);
  expect(result.current.hasMore).toBe(true);

  // With the reveal row on the second page, the second page is as far as it goes.
  rerender({ reveal: 7 });
  act(() => result.current.loadMore());
  expect(result.current.rows).toHaveLength(15);
  act(() => result.current.showLess());
  expect(result.current.rows).toHaveLength(10);
  expect(result.current.canShowLess).toBe(false);
});

it("offers no Show less when every row is listed", () => {
  const fetch = vi.fn();
  const { result } = renderHook(() =>
    useSidebarDisplayPagination(rows, "project", undefined, false, fetch),
  );
  expect(result.current.rows).toHaveLength(100);
  expect(result.current.canShowLess).toBe(false);
});
