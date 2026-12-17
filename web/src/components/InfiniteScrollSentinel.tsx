import { useCallback, useContext, useEffect, useRef, useState, type RefObject } from "react";
import { Loader2Icon } from "lucide-react";
import { SidebarConfigContext } from "@/lib/sidebarConfig";
import { cn } from "@/lib/utils";

export interface AutoLoadBudget {
  scope: string;
  count: number;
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
}) {
  const [revision, setRevision] = useState(0);
  const sentinelRef = useRef<Element>(null);
  const inFlight = useRef(false);
  // Read from the fetch's own outcome, since the error can render after the next observer check.
  const lastLoadFailed = useRef(false);
  const localBudget = useRef<AutoLoadBudget>({ scope: scopeKey ?? "", count: 0 });
  if (localBudget.current.scope !== (scopeKey ?? "")) {
    localBudget.current = { scope: scopeKey ?? "", count: 0 };
  }
  const budget = suppliedBudget ?? localBudget;
  useEffect(() => {
    if (!paused) lastLoadFailed.current = false;
  }, [paused]);
  const autoLoadsLeft = useCallback(() => budget.current.count < limit, [budget, limit]);
  const load = useCallback(
    (automatic: boolean) => {
      if (!hasMore || isFetching || inFlight.current) return;
      if (automatic && (!autoLoadsLeft() || lastLoadFailed.current)) return;
      if (!automatic) lastLoadFailed.current = false;
      if (automatic) budget.current.count += 1;
      inFlight.current = true;
      let pending: unknown;
      try {
        pending = fetchMore();
      } catch {
        if (pauseAfterError) lastLoadFailed.current = true;
        pending = undefined;
      }
      // Look again after each page, unless it was the last; the render that drops `hasMore`
      // can come after the next observer check.
      let lastPage = false;
      void Promise.resolve(pending)
        .then((result) => {
          if (pauseAfterError && resultField(result, "isError") === true) {
            lastLoadFailed.current = true;
          }
          lastPage = resultField(result, "hasNextPage") === false;
        })
        .catch(() => {
          if (pauseAfterError) lastLoadFailed.current = true;
        })
        .finally(() => {
          inFlight.current = false;
          if (!lastPage) setRevision((value) => value + 1);
        });
    },
    [hasMore, isFetching, fetchMore, budget, autoLoadsLeft, pauseAfterError],
  );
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
  return { sentinelRef, load };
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
}: {
  hasMore: boolean;
  isFetching: boolean;
  fetchMore: () => unknown;
  scrollRoot: RefObject<HTMLElement | null>;
  indent?: boolean;
  scopeKey?: string;
  maxAutoLoads?: number;
  budgetRef?: RefObject<AutoLoadBudget>;
}) {
  const config = useContext(SidebarConfigContext);
  const limit = maxAutoLoads ?? config.maxAutoLoads;
  const localBudget = useRef<AutoLoadBudget>({ scope: scopeKey, count: 0 });
  const budget = budgetRef ?? localBudget;
  if (budget.current.scope !== scopeKey) budget.current = { scope: scopeKey, count: 0 };
  const { sentinelRef, load } = useLoadMoreWhenVisible<HTMLButtonElement>({
    hasMore,
    isFetching,
    fetchMore,
    scrollRoot,
    budget,
    limit,
    scopeKey,
    pauseAfterError: false,
  });
  if (!hasMore) return null;
  return (
    <button
      ref={sentinelRef}
      type="button"
      disabled={isFetching}
      onClick={() => load(false)}
      className={cn(
        "flex w-full cursor-pointer items-center justify-center gap-1.5 rounded-md px-2 py-1.5 text-muted-foreground text-sm hover:bg-muted disabled:pointer-events-none disabled:opacity-50",
        indent && "pl-5",
      )}
    >
      {isFetching ? (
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
