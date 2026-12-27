import { useCallback, useEffect, useMemo, useRef, useState } from "react";

/** Count listed rows, keeping a run's first two rows on the same page. */
function listedRowsShown<T>(
  rows: T[],
  listedIndexes: number[],
  limit: number,
  continuesPrevious?: (row: T, previous: T) => boolean,
): number {
  const shown = Math.min(limit, listedIndexes.length);
  const end = shown < listedIndexes.length ? listedIndexes[shown] : rows.length;
  if (
    end < rows.length &&
    continuesPrevious?.(rows[end], rows[end - 1]) &&
    (end < 2 || !continuesPrevious(rows[end - 1], rows[end - 2]))
  ) {
    return shown + 1;
  }
  return shown;
}

/** Most backend pages one Show more click fetches while looking for a listed row. */
export const SIDEBAR_PAGES_PER_CLICK = 20;

/**
 * Page the display independently of the retained cache and backend page size.
 * The window grows by whole pages to keep the row at `revealIndex` visible.
 * Pages count only rows `isListed` accepts; the others stay with the listed row before them.
 * With `continuesPrevious`, a run's first two rows stay on the same page.
 * With `pageVersion` (a count of fetched backend pages), a click keeps fetching past pages
 * that add no listed row; without it, a click fetches one page.
 */
export function useSidebarDisplayPagination<T>(
  rows: T[],
  scopeKey: string,
  configuredSize: number | false | undefined,
  hasNextPage: boolean,
  fetchNextPage: () => unknown,
  revealIndex = -1,
  isListed?: (row: T) => boolean,
  pageVersion?: number,
  continuesPrevious?: (row: T, previous: T) => boolean,
) {
  const pageSize =
    typeof configuredSize === "number" && Number.isSafeInteger(configuredSize) && configuredSize > 0
      ? configuredSize
      : undefined;
  const key = JSON.stringify([scopeKey, pageSize]);
  const listedIndexes = useMemo(
    () => rows.flatMap((row, index) => (!isListed || isListed(row) ? [index] : [])),
    [rows, isListed],
  );
  const listedAfterReveal = listedIndexes.findIndex((index) => index > revealIndex);
  const revealPosition = (listedAfterReveal === -1 ? listedIndexes.length : listedAfterReveal) - 1;
  const [window, setWindow] = useState({ key, limit: pageSize ?? Infinity });
  let limit = window.key === key ? window.limit : (pageSize ?? Infinity);
  if (
    pageSize !== undefined &&
    revealPosition >= listedRowsShown(rows, listedIndexes, limit, continuesPrevious)
  ) {
    limit += Math.ceil((revealPosition + 1 - limit) / pageSize) * pageSize;
  }
  if (window.key !== key || window.limit !== limit) setWindow({ key, limit });
  const shown = listedRowsShown(rows, listedIndexes, limit, continuesPrevious);
  const end = shown < listedIndexes.length ? listedIndexes[shown] : rows.length;
  const visibleRows = useMemo(
    () => (pageSize === undefined ? rows : rows.slice(0, end)),
    [rows, end, pageSize],
  );
  const hasCachedRows = shown < listedIndexes.length;
  const pageVersionRef = useRef(pageVersion);
  pageVersionRef.current = pageVersion;
  const fetchIdRef = useRef(0);
  const [pending, setPending] = useState<{
    key: string;
    listedCount: number;
    pageVersion: number | undefined;
    remaining: number;
    fetchId: number;
    settled: boolean;
  } | null>(null);
  const fetchWalkPage = useCallback(
    (walk: {
      key: string;
      listedCount: number;
      pageVersion: number | undefined;
      remaining: number;
    }) => {
      const fetchId = ++fetchIdRef.current;
      setPending({ ...walk, fetchId, settled: false });
      // Only this fetch's own outcome may end the walk; a later fetch owns it after that.
      const settle = (failed: boolean) =>
        setPending((current) =>
          current?.fetchId !== fetchId ? current : failed ? null : { ...current, settled: true },
        );
      const page = fetchNextPage();
      if (!page || typeof page !== "object" || !("then" in page)) {
        settle(false);
        return page;
      }
      return Promise.resolve(page).then(
        (result) => {
          settle(
            Boolean(result && typeof result === "object" && "isError" in result && result.isError),
          );
          return result;
        },
        (error: unknown) => {
          settle(true);
          throw error;
        },
      );
    },
    [fetchNextPage],
  );
  useEffect(() => {
    if (!pending) return;
    if (pending.key !== key || listedIndexes.length > pending.listedCount || !hasNextPage) {
      setPending(null);
      return;
    }
    if (pending.pageVersion === pageVersion) {
      // A fetch that settled without a page (e.g. cancelled by a refetch) ends the walk.
      if (pending.settled) setPending(null);
      return;
    }
    if (pending.remaining === 0) {
      setPending(null);
      return;
    }
    void Promise.resolve(
      fetchWalkPage({ ...pending, pageVersion, remaining: pending.remaining - 1 }),
    ).catch(() => undefined);
  }, [pending, key, listedIndexes.length, hasNextPage, pageVersion, fetchWalkPage]);
  const loadMore = useCallback(() => {
    if (pending?.key === key) return;

    if (pageSize !== undefined) {
      setWindow({ key, limit: Math.max(limit, shown + pageSize) });
    }
    // Reveal retained rows before requesting another backend page.
    if (hasCachedRows || !hasNextPage) return;
    if (pageSize === undefined || pageVersionRef.current === undefined) return fetchNextPage();
    return fetchWalkPage({
      key,
      listedCount: listedIndexes.length,
      pageVersion: pageVersionRef.current,
      remaining: SIDEBAR_PAGES_PER_CLICK - 1,
    });
  }, [
    pageSize,
    key,
    limit,
    shown,
    listedIndexes.length,
    hasCachedRows,
    hasNextPage,
    fetchNextPage,
    fetchWalkPage,
    pending,
  ]);
  return {
    rows: visibleRows,
    hasMore: hasCachedRows || hasNextPage,
    loadMore,
    isLoadingMore: pending?.key === key,
    maxAutoLoads: pageSize === undefined ? undefined : 0,
  };
}
