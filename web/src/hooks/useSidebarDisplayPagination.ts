import { useCallback, useMemo, useState } from "react";

/**
 * Page the display independently of the retained cache and backend page size.
 * The window grows by whole pages to keep the row at `revealIndex` visible.
 * Pages count only rows `isListed` accepts; the others stay with the listed row before them.
 */
export function useSidebarDisplayPagination<T>(
  rows: T[],
  scopeKey: string,
  configuredSize: number | false | undefined,
  hasNextPage: boolean,
  fetchNextPage: () => unknown,
  revealIndex = -1,
  isListed?: (row: T) => boolean,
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
  // Grows a limit by whole pages until it lists the reveal row.
  const growToReveal = (from: number) =>
    pageSize !== undefined && revealPosition >= from
      ? from + Math.ceil((revealPosition + 1 - from) / pageSize) * pageSize
      : from;
  const [window, setWindow] = useState({ key, limit: pageSize ?? Infinity });
  const limit = growToReveal(window.key === key ? window.limit : (pageSize ?? Infinity));
  if (window.key !== key || window.limit !== limit) setWindow({ key, limit });
  const end = limit < listedIndexes.length ? listedIndexes[limit] : rows.length;
  const visibleRows = useMemo(
    () => (pageSize === undefined ? rows : rows.slice(0, end)),
    [rows, end, pageSize],
  );
  const hasCachedRows = listedIndexes.length > limit;
  // Show less returns to the first page, or the fewest pages that still list the reveal row.
  const fewestPagesLimit = growToReveal(pageSize ?? Infinity);
  const canShowLess = limit > fewestPagesLimit && listedIndexes.length > fewestPagesLimit;
  const showLess = useCallback(() => {
    setWindow({ key, limit: fewestPagesLimit });
  }, [key, fewestPagesLimit]);
  const loadMore = useCallback(() => {
    if (pageSize !== undefined) {
      setWindow({ key, limit: Math.max(limit, Math.min(listedIndexes.length, limit) + pageSize) });
    }
    // Reveal retained rows before requesting another backend page.
    return !hasCachedRows && hasNextPage ? fetchNextPage() : undefined;
  }, [pageSize, key, limit, listedIndexes.length, hasCachedRows, hasNextPage, fetchNextPage]);
  return {
    rows: visibleRows,
    hasMore: hasCachedRows || hasNextPage,
    loadMore,
    canShowLess,
    showLess,
    maxAutoLoads: pageSize === undefined ? undefined : 0,
  };
}
