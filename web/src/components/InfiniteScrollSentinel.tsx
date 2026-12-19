import { useCallback, useContext, useEffect, useRef, useState, type RefObject } from "react";
import { Loader2Icon } from "lucide-react";
import { SidebarConfigContext } from "@/lib/sidebarConfig";
import { cn } from "@/lib/utils";

export interface AutoLoadBudget {
  scope: string;
  count: number;
}

/**
 * Most pages one load on request fetches while none of them shows a new row. A page can hold
 * only rows listed elsewhere, such as sessions filed in project folders.
 */
export const MAX_PAGES_PER_LOAD_MORE = 10;

/** A load on request that is still fetching: the rows shown when it started, and its pages. */
interface LoadRequest {
  scope: string;
  shownCount: number;
  pages: number;
}

/** A field of a TanStack Query page result, when the fetch settled with one. */
function resultField(result: unknown, field: "isError" | "hasNextPage"): unknown {
  return typeof result === "object" && result !== null && field in result
    ? (result as Record<string, unknown>)[field]
    : undefined;
}

/**
 * Loads the next page when the returned sentinel comes within 200 px of view, and again after
 * each load while it stays there. `load(false)` loads on request, outside the automatic budget.
 * With `shownCount`, a load on request goes on, up to MAX_PAGES_PER_LOAD_MORE pages, until the
 * list shows more rows than when it started; `loading` is set until then.
 */
export function useLoadMoreWhenVisible<Element extends HTMLElement>({
  hasMore,
  isFetching,
  fetchMore,
  scrollRoot,
  budget: suppliedBudget,
  limit = Number.POSITIVE_INFINITY,
  scopeKey,
  paused = false,
  pauseAfterError = true,
  shownCount,
}: {
  hasMore: boolean;
  isFetching: boolean;
  fetchMore: () => unknown;
  /** The scroll box to watch; a null ref watches the viewport. */
  scrollRoot: RefObject<HTMLElement | null>;
  budget?: RefObject<AutoLoadBudget>;
  limit?: number;
  scopeKey?: string;
  /** Stops automatic loads while set. */
  paused?: boolean;
  /** After a failed page, wait for a manual `load(false)` rather than trying again on its own. */
  pauseAfterError?: boolean;
  /** Rows the list shows; pass it when a page can hold only rows the list doesn't show. */
  shownCount?: number;
}) {
  const [revision, setRevision] = useState(0);
  const sentinelRef = useRef<Element>(null);
  const inFlight = useRef(false);
  // Read from the fetch's own outcome, since the error can render after the next observer check.
  const lastLoadFailed = useRef(false);
  const scope = scopeKey ?? "";
  const localBudget = useRef<AutoLoadBudget>({ scope, count: 0 });
  if (localBudget.current.scope !== scope) {
    localBudget.current = { scope, count: 0 };
  }
  const budget = suppliedBudget ?? localBudget;
  // A ref, so the page count holds even while a stream of page renders defers effect updates.
  const request = useRef<LoadRequest | null>(null);
  const [requestScope, setRequestScope] = useState<string | null>(null);
  const endRequest = useCallback(() => {
    request.current = null;
    setRequestScope(null);
  }, []);
  useEffect(() => {
    if (!paused) lastLoadFailed.current = false;
  }, [paused]);
  const autoLoadsLeft = useCallback(() => budget.current.count < limit, [budget, limit]);
  /** Starts one page, returning whether it did. */
  const fetchPage = useCallback(
    (automatic: boolean) => {
      if (!hasMore || isFetching || inFlight.current) return false;
      if (automatic && (!autoLoadsLeft() || lastLoadFailed.current)) return false;
      if (!automatic) lastLoadFailed.current = false;
      if (automatic) budget.current.count += 1;
      inFlight.current = true;
      let failed = false;
      let pending: unknown;
      try {
        pending = fetchMore();
      } catch {
        failed = true;
        pending = undefined;
      }
      // Look again after each page, unless it was the last; the render that drops `hasMore`
      // can come after the next observer check.
      let lastPage = false;
      void Promise.resolve(pending)
        .then((result) => {
          if (resultField(result, "isError") === true) failed = true;
          lastPage = resultField(result, "hasNextPage") === false;
        })
        .catch(() => {
          failed = true;
        })
        .finally(() => {
          inFlight.current = false;
          if (failed && pauseAfterError) lastLoadFailed.current = true;
          // The list reports a failure, and a last page leaves nothing to load.
          if (failed || lastPage) endRequest();
          if (!lastPage) setRevision((value) => value + 1);
        });
      return true;
    },
    [hasMore, isFetching, fetchMore, budget, autoLoadsLeft, pauseAfterError, endRequest],
  );
  const load = useCallback(
    (automatic: boolean) => {
      if (!fetchPage(automatic) || automatic || shownCount === undefined) return;
      request.current = { scope, shownCount, pages: 1 };
      setRequestScope(scope);
    },
    [fetchPage, shownCount, scope],
  );
  // Continues a load on request once its page has rendered: lists clear `isFetching` only
  // with the page's rows, so `shownCount` then says whether the page showed any.
  useEffect(() => {
    const current = request.current;
    if (!current || (current.scope === scope && (isFetching || inFlight.current))) return;
    if (
      current.scope !== scope ||
      !hasMore ||
      shownCount === undefined ||
      shownCount > current.shownCount ||
      current.pages >= MAX_PAGES_PER_LOAD_MORE
    ) {
      endRequest();
    } else if (fetchPage(false)) {
      current.pages += 1;
    }
  }, [revision, scope, isFetching, hasMore, shownCount, fetchPage, endRequest]);
  const loading = requestScope === scope;
  useEffect(() => {
    const element = sentinelRef.current;
    if (!element || !hasMore || paused || !autoLoadsLeft()) return;
    // Without an observer, pages still load on request through `load(false)`.
    if (typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0]?.isIntersecting) load(true);
      },
      { root: scrollRoot.current, rootMargin: "200px" },
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, [hasMore, paused, autoLoadsLeft, load, scrollRoot, revision, scopeKey]);
  return { sentinelRef, load, loading };
}

export function InfiniteScrollSentinel({
  hasMore,
  isFetching,
  fetchMore,
  scrollRoot,
  indent,
  scopeKey = "sessions",
  maxAutoLoads,
  budgetRef,
  shownCount,
}: {
  hasMore: boolean;
  isFetching: boolean;
  fetchMore: () => unknown;
  scrollRoot: RefObject<HTMLElement | null>;
  indent?: boolean;
  scopeKey?: string;
  maxAutoLoads?: number;
  budgetRef?: RefObject<AutoLoadBudget>;
  /** Rows the list shows above the button; a click loads until it shows more. */
  shownCount?: number;
}) {
  const config = useContext(SidebarConfigContext);
  const limit = maxAutoLoads ?? config.maxAutoLoads;
  const localBudget = useRef<AutoLoadBudget>({ scope: scopeKey, count: 0 });
  const budget = budgetRef ?? localBudget;
  if (budget.current.scope !== scopeKey) budget.current = { scope: scopeKey, count: 0 };
  const { sentinelRef, load, loading } = useLoadMoreWhenVisible<HTMLButtonElement>({
    hasMore,
    isFetching,
    fetchMore,
    scrollRoot,
    budget,
    limit,
    scopeKey,
    pauseAfterError: false,
    shownCount,
  });
  if (!hasMore) return null;
  const busy = isFetching || loading;
  return (
    <button
      ref={sentinelRef}
      type="button"
      disabled={busy}
      onClick={() => load(false)}
      className={cn(
        "flex w-full cursor-pointer items-center justify-center gap-1.5 rounded-md px-2 py-1.5 text-muted-foreground text-sm hover:bg-muted disabled:pointer-events-none disabled:opacity-50",
        indent && "pl-5",
      )}
    >
      {busy ? (
        <>
          <Loader2Icon className="size-3 animate-spin" />
          Loading…
        </>
      ) : (
        "Load more"
      )}
    </button>
  );
}
