import { useCallback, useEffect, useMemo, useRef, useState } from "react";

/**
 * Page the display independently of the retained cache and backend page size.
 * The window grows by whole pages to keep the row at `revealIndex` visible.
 * Pages count only rows `isListed` accepts; the others stay with the listed row before them.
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
  if (pageSize !== undefined && revealPosition >= limit) {
    limit += Math.ceil((revealPosition + 1 - limit) / pageSize) * pageSize;
  }
  if (window.key !== key || window.limit !== limit) setWindow({ key, limit });
  const end = limit < listedIndexes.length ? listedIndexes[limit] : rows.length;
  const visibleRows = useMemo(
    () => (pageSize === undefined ? rows : rows.slice(0, end)),
    [rows, end, pageSize],
  );
  const hasCachedRows = listedIndexes.length > limit;
  const pageVersionRef = useRef(pageVersion);
  pageVersionRef.current = pageVersion;
  const [pending, setPending] = useState<{
    key: string;
    listedCount: number;
    pageVersion: unknown;
    remaining: number;
  } | null>(null);
  const fetchPage = useCallback(() => {
    const page = fetchNextPage();
    if (!page || typeof page !== "object" || !("then" in page)) return page;
    return Promise.resolve(page).then(
      (result) => {
        if (result && typeof result === "object" && "isError" in result && result.isError)
          setPending(null);
        return result;
      },
      () => setPending(null),
    );
  }, [fetchNextPage]);
  useEffect(() => {
    if (!pending) return;
    if (pending.key !== key || listedIndexes.length > pending.listedCount || !hasNextPage) {
      setPending(null);
      return;
    }
    // Continue only after a fetched page arrives, even if all its rows were filtered out.
    if (pending.pageVersion === pageVersion) return;
    if (pending.remaining === 0) {
      setPending(null);
      return;
    }
    setPending({ ...pending, pageVersion, remaining: pending.remaining - 1 });
    void fetchPage();
  }, [pending, key, listedIndexes.length, hasNextPage, pageVersion, fetchPage]);
  const loadMore = useCallback(() => {
    if (pending?.key === key) return;

    if (pageSize !== undefined) {
      setWindow({ key, limit: Math.max(limit, Math.min(listedIndexes.length, limit) + pageSize) });
    }
    // Reveal retained rows before requesting another backend page.
    if (hasCachedRows || !hasNextPage) return;
    if (pageSize !== undefined && pageVersionRef.current !== undefined) {
      // One click walks at most twenty server pages; a later click can continue.
      setPending({
        key,
        listedCount: listedIndexes.length,
        pageVersion: pageVersionRef.current,
        remaining: 19,
      });
    }
    return fetchPage();
  }, [pageSize, key, limit, listedIndexes.length, hasCachedRows, hasNextPage, fetchPage, pending]);
  return {
    rows: visibleRows,
    hasMore: hasCachedRows || hasNextPage,
    loadMore,
    isLoadingMore: pending?.key === key,
    maxAutoLoads: pageSize === undefined ? undefined : 0,
  };
}
