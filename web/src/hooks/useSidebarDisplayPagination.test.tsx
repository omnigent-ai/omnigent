import { useState } from "react";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import {
  SIDEBAR_PAGES_PER_CLICK,
  useSidebarDisplayPagination,
} from "./useSidebarDisplayPagination";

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

it("keeps the first two rows of a run together and adds a full page after them", () => {
  const fetch = vi.fn();
  const continuesPrevious = (row: number, previous: number) =>
    row >= 4 && row <= 8 && previous >= 4 && previous <= 8;
  const { result, rerender } = renderHook(
    ({ data, size, revealIndex }) =>
      useSidebarDisplayPagination(
        data,
        "sessions",
        size,
        false,
        fetch,
        revealIndex,
        undefined,
        undefined,
        continuesPrevious,
      ),
    { initialProps: { data: rows, size: 5, revealIndex: -1 } },
  );
  expect(result.current.rows).toEqual(rows.slice(0, 6));
  rerender({ data: rows, size: 5, revealIndex: 5 });
  expect(result.current.rows).toEqual(rows.slice(0, 6));
  act(() => result.current.loadMore());
  expect(result.current.rows).toEqual(rows.slice(0, 11));
  // A boundary already inside a run stays at the configured size.
  rerender({ data: rows, size: 6, revealIndex: 5 });
  expect(result.current.rows).toEqual(rows.slice(0, 6));
  rerender({ data: rows.slice(0, 6), size: 5, revealIndex: 5 });
  expect(result.current.rows).toEqual(rows.slice(0, 6));
  expect(result.current.hasMore).toBe(false);
  rerender({ data: rows, size: 5, revealIndex: 6 });
  expect(result.current.rows).toEqual(rows.slice(0, 10));
  expect(fetch).not.toHaveBeenCalled();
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

it.each([
  { later: [[4]], rows: [0, 1, 2, 3, 4], hasMore: false },
  { later: [[]], rows: [0, 1, 2, 3], hasMore: false },
  { later: [[4], [5]], rows: [0, 1, 2, 3, 4], hasMore: true },
])("skips pages with no listed rows after one click (later pages: $later)", async (outcome) => {
  const pages = [[0, 1], [2, 3], ...outcome.later];
  const fetch = vi.fn();
  const { result } = renderHook(() => {
    const [page, setPage] = useState(0);
    return useSidebarDisplayPagination(
      pages.slice(0, page + 1).flat(),
      "project",
      2,
      page < pages.length - 1,
      async () => {
        fetch();
        setPage((value) => value + 1);
      },
      -1,
      (row) => row !== 2 && row !== 3,
      page,
    );
  });
  expect(fetch).not.toHaveBeenCalled();
  await act(async () => result.current.loadMore());
  // A listed row or the last page ends the walk.
  await waitFor(() => expect(result.current.rows).toEqual(outcome.rows));
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(result.current.hasMore).toBe(outcome.hasMore);
  expect(result.current.isLoadingMore).toBe(false);
});

it.each([
  { pageVersion: undefined, settle: "resolve" },
  // A refetch cancels the page fetch, which then resolves without a page.
  { pageVersion: 0, settle: "resolve" },
  { pageVersion: 0, settle: "reject" },
] as const)(
  "fetches once when a click adds no backend page and allows another click (page version: $pageVersion, $settle)",
  async ({ pageVersion, settle }) => {
    let settlePage: () => void = () => undefined;
    const fetch = vi.fn(
      () =>
        new Promise<void>((resolve, reject) => {
          settlePage = () => (settle === "reject" ? reject(new Error("offline")) : resolve());
        }),
    );
    const { result, rerender } = renderHook(
      ({ listRows }) =>
        useSidebarDisplayPagination(listRows, "list", 2, true, fetch, -1, undefined, pageVersion),
      { initialProps: { listRows: [0, 1] } },
    );
    let click: unknown;
    act(() => {
      click = result.current.loadMore();
    });
    // A cache update re-memoises the rows before the requested page settles.
    rerender({ listRows: [0, 1] });
    rerender({ listRows: [0, 1] });
    await act(async () => {
      settlePage();
      await Promise.resolve(click).catch(() => undefined);
    });
    if (settle === "reject") await expect(click).rejects.toThrow("offline");
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(result.current.isLoadingMore).toBe(false);
    act(() => void Promise.resolve(result.current.loadMore()).catch(() => undefined));
    expect(fetch).toHaveBeenCalledTimes(2);
  },
);

it("bounds a click's page walk and lets another click reach a later row", async () => {
  const fetch = vi.fn();
  const lastHiddenPage = SIDEBAR_PAGES_PER_CLICK + 4;
  const { result } = renderHook(() => {
    const [page, setPage] = useState(0);
    return useSidebarDisplayPagination(
      page > lastHiddenPage ? ["late"] : [],
      "project",
      2,
      true,
      async () => {
        fetch();
        setPage((value) => value + 1);
      },
      -1,
      undefined,
      page,
    );
  });
  await act(async () => result.current.loadMore());
  await waitFor(() => expect(result.current.isLoadingMore).toBe(false));
  expect(fetch).toHaveBeenCalledTimes(SIDEBAR_PAGES_PER_CLICK);
  expect(result.current.rows).toEqual([]);
  expect(result.current.hasMore).toBe(true);
  await act(async () => result.current.loadMore());
  await waitFor(() => expect(result.current.rows).toEqual(["late"]));
  expect(fetch).toHaveBeenCalledTimes(lastHiddenPage + 1);
  expect(result.current.isLoadingMore).toBe(false);
});

it("ends a pending page walk when the folder scope changes", async () => {
  const resolvers: (() => void)[] = [];
  const fetch = vi.fn(
    () =>
      new Promise<void>((resolve) => {
        resolvers.push(resolve);
      }),
  );
  const { result, rerender } = renderHook(
    ({ scope, page }) =>
      useSidebarDisplayPagination([], scope, 2, true, fetch, -1, undefined, page),
    { initialProps: { scope: "expanded", page: 1 } },
  );
  act(() => void result.current.loadMore());
  expect(result.current.isLoadingMore).toBe(true);
  rerender({ scope: "collapsed", page: 2 });
  expect(result.current.isLoadingMore).toBe(false);
  // The old scope's fetch settling later neither continues nor ends the new scope's walk.
  act(() => void result.current.loadMore());
  await act(async () => resolvers[0]());
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(result.current.isLoadingMore).toBe(true);
});
