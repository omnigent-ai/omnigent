import { useEffect, useRef, useState } from "react";
import { GitCommitHorizontalIcon, GitPullRequestIcon } from "lucide-react";
import { skipToken, useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  canEditBoard,
  factoryKeys,
  listFactoryLineStats,
  listFactoryMergedPrs,
  rebuildFactoryMergedPrs,
  type FactoryMergedPrPage,
  type FactoryPrBuild,
} from "@/lib/factoryApi";
import { parseHttpUrl } from "@/lib/openLinkInApp";
import { ApiError } from "@/lib/sessionsApi";
import { TicketPullRequestLink } from "./TicketPullRequestLink";

const LINE_FIELDS = ["added", "removed", "raw_added", "raw_removed", "files"] as const;
/** One click runs at most this many server steps, within this wall-clock budget. */
const REBUILD_MAX_STEPS = 30;
const REBUILD_BUDGET_MS = 90_000;
const REBUILD_STEP_GAP_MS = 1_000;
/** Busy and rate-limited replies share one retry budget per click. */
const REBUILD_RETRY_BUDGET = 6;
const REBUILD_BACKOFF_MS = [1_000, 2_000, 4_000];

type RebuildPause = "steps" | "time" | "busy" | "stopped";
type RebuildRun =
  | { status: "idle" }
  | { status: "running"; steps: number; stopping: boolean }
  | { status: "paused"; steps: number; reason: RebuildPause; settledAt: number }
  | { status: "failed"; message: string };
type RebuildOutcome = { kind: "done" } | { kind: "paused"; reason: RebuildPause; steps: number };

function sameSnapshot(pages: FactoryMergedPrPage[]): boolean {
  const generation = pages[0]?.refresh?.generation;
  return (
    typeof generation === "string" &&
    generation.length > 0 &&
    pages.every((page) => page.refresh?.complete === true && page.refresh.generation === generation)
  );
}

function denied(error: unknown): boolean {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}

function busyOrRateLimited(error: unknown): error is ApiError {
  return (
    error instanceof ApiError &&
    (error.status === 429 || (error.status === 409 && error.code === "refresh_busy"))
  );
}

/** Waits 1 s, 2 s, then 4 s, or the server's Retry-After when that is longer. */
function retryDelayMs(retry: number, retryAfterMs: number | null): number {
  const scheduled = REBUILD_BACKOFF_MS[Math.min(retry, REBUILD_BACKOFF_MS.length) - 1];
  return Math.max(scheduled, retryAfterMs ?? 0);
}

function isAbortError(error: unknown): boolean {
  return (error as { name?: unknown } | null)?.name === "AbortError";
}

/** Resolves after `ms`, or at once when the signal aborts. */
function waitUnlessAborted(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const finishOnAbort = () => finish();
    const finish = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", finishOnAbort);
      resolve();
    };
    if (signal.aborted) {
      finish();
      return;
    }
    timer = setTimeout(finish, ms);
    signal.addEventListener("abort", finishOnAbort, { once: true });
  });
}

/** Rejects as soon as the signal aborts, even if the request itself never settles. */
function untilAborted<T>(request: Promise<T>, signal: AbortSignal): Promise<T> {
  return new Promise((resolve, reject) => {
    const abort = () => reject(new DOMException("The request was aborted.", "AbortError"));
    if (signal.aborted) {
      abort();
      return;
    }
    signal.addEventListener("abort", abort, { once: true });
    request.then(
      (value) => {
        signal.removeEventListener("abort", abort);
        resolve(value);
      },
      (error: unknown) => {
        signal.removeEventListener("abort", abort);
        reject(error);
      },
    );
  });
}

/**
 * Runs build steps one after another, each awaiting the last, until a stop condition.
 * Stop, leaving the view and the wall-clock budget all abort the pending request.
 */
async function runRebuildSteps(
  projectId: string,
  signal: AbortSignal,
  onStep: (build: FactoryPrBuild, steps: number) => void,
): Promise<RebuildOutcome> {
  const startedAt = Date.now();
  // The retry budget is shared by every step of one click.
  const count = { steps: 0, retries: 0 };
  // Aborted by Stop, leaving the view, or the budget running out.
  const live = new AbortController();
  const abortLive = () => live.abort();
  signal.addEventListener("abort", abortLive, { once: true });
  const deadline = setTimeout(abortLive, REBUILD_BUDGET_MS);
  const elapsedMs = () => Date.now() - startedAt;
  // A live abort is a stop when the user stopped, and otherwise the budget.
  const pausedBy = (reason: RebuildPause): RebuildOutcome => ({
    kind: "paused",
    reason: signal.aborted ? "stopped" : reason,
    steps: count.steps,
  });
  async function nextStep(): Promise<RebuildOutcome> {
    if (live.signal.aborted) return pausedBy("time");
    // Nothing is sent or waited for once the wall-clock budget is spent.
    if (elapsedMs() >= REBUILD_BUDGET_MS) return pausedBy("time");
    let build: FactoryPrBuild;
    try {
      build = await untilAborted(rebuildFactoryMergedPrs(projectId, live.signal), live.signal);
    } catch (error) {
      if (live.signal.aborted && isAbortError(error)) return pausedBy("time");
      if (!busyOrRateLimited(error)) throw error;
      count.retries += 1;
      if (count.retries > REBUILD_RETRY_BUDGET)
        return { kind: "paused", reason: "busy", steps: count.steps };
      const delayMs = retryDelayMs(count.retries, error.retryAfterMs);
      if (elapsedMs() + delayMs >= REBUILD_BUDGET_MS) return pausedBy("time");
      await waitUnlessAborted(delayMs, live.signal);
      return nextStep();
    }
    count.steps += 1;
    onStep(build, count.steps);
    if (!build.building) return { kind: "done" };
    if (count.steps >= REBUILD_MAX_STEPS)
      return { kind: "paused", reason: "steps", steps: count.steps };
    if (elapsedMs() >= REBUILD_BUDGET_MS) return pausedBy("time");
    await waitUnlessAborted(REBUILD_STEP_GAP_MS, live.signal);
    return nextStep();
  }
  try {
    return await nextStep();
  } finally {
    clearTimeout(deadline);
    signal.removeEventListener("abort", abortLive);
  }
}

function stepsLabel(count: number): string {
  return `${count} ${count === 1 ? "step" : "steps"}`;
}

function recordedDate(seconds: number | null | undefined): string {
  if (seconds == null) return "Date unavailable";
  const date = new Date(seconds * 1_000);
  return Number.isFinite(date.getTime()) ? date.toISOString().slice(0, 10) : "Date unavailable";
}

/** Mounted only after explicit Factory/beta availability; reads begin on opening. */
export function FactoryProjectPrMetrics({
  projectId,
  permissionLevel,
  embedded = false,
  active = true,
}: {
  projectId: string;
  permissionLevel: number;
  embedded?: boolean;
  active?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [build, setBuild] = useState<FactoryPrBuild | null>(null);
  const [run, setRun] = useState<RebuildRun>({ status: "idle" });
  // Set while a rebuild loop runs: a second click is ignored, and unmount aborts it.
  const rebuildAbort = useRef<AbortController | null>(null);
  useEffect(() => () => rebuildAbort.current?.abort(), [projectId]);
  // Leaving the section or closing the dialog stops the loop before its next POST.
  const viewing = embedded ? active : open;
  useEffect(() => {
    if (!viewing) rebuildAbort.current?.abort();
  }, [viewing]);
  const client = useQueryClient();
  const mergedKey = factoryKeys.mergedPrs(projectId);
  const statsKey = factoryKeys.lineStats(projectId);
  const refusalKey = factoryKeys.prMetricsRefusal(projectId);
  const refusal = useQuery({
    queryKey: refusalKey,
    queryFn: skipToken,
    initialData: false,
    gcTime: Infinity,
  });
  function refuse(currentKey?: readonly unknown[]) {
    rebuildAbort.current?.abort();
    client.setQueryData(refusalKey, true);
    const current = currentKey
      ? client.getQueryCache().find({ queryKey: currentKey, exact: true })
      : undefined;
    // Older reads of either list cannot restore availability after a refusal.
    for (const queryKey of [mergedKey, statsKey]) {
      void client.cancelQueries({ queryKey, exact: true, predicate: (query) => query !== current });
    }
  }
  async function readMetrics<T>(
    key: readonly unknown[],
    signal: AbortSignal,
    read: () => Promise<T>,
  ): Promise<T> {
    try {
      const data = await read();
      if (!signal.aborted) client.setQueryData(refusalKey, false);
      return data;
    } catch (error) {
      if (denied(error) && !signal.aborted) refuse(key);
      throw error;
    }
  }
  const merged = useInfiniteQuery({
    queryKey: mergedKey,
    queryFn: ({ pageParam, signal }) =>
      readMetrics(mergedKey, signal, () => listFactoryMergedPrs(projectId, pageParam, signal)),
    initialPageParam: null as string | null,
    getNextPageParam: (last, pages) => (sameSnapshot(pages) ? last.next_cursor : undefined),
    enabled: (embedded ? active : open) && !refusal.data,
    retry: false,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const stats = useInfiniteQuery({
    queryKey: statsKey,
    queryFn: ({ pageParam, signal }) =>
      readMetrics(statsKey, signal, () => listFactoryLineStats(projectId, pageParam, signal)),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
    enabled: (embedded ? active : open) && !refusal.data,
    retry: false,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  // Starts only from an explicit click; nothing here runs on open, reload or focus.
  async function startRebuild() {
    if (rebuildAbort.current) return;
    const controller = new AbortController();
    rebuildAbort.current = controller;
    void client.cancelQueries({ queryKey: mergedKey, exact: true });
    setRun({ status: "running", steps: 0, stopping: false });
    try {
      const outcome = await runRebuildSteps(projectId, controller.signal, (next, steps) => {
        setBuild(next);
        setRun({ status: "running", steps, stopping: controller.signal.aborted });
      });
      setRun(
        outcome.kind === "done"
          ? { status: "idle" }
          : {
              status: "paused",
              steps: outcome.steps,
              reason: outcome.reason,
              settledAt: Date.now(),
            },
      );
      if (!client.getQueryData(refusalKey))
        void client.invalidateQueries({ queryKey: mergedKey, exact: true });
    } catch (error) {
      if (denied(error)) {
        refuse();
        setRun({ status: "idle" });
      } else {
        setRun({
          status: "failed",
          message: error instanceof Error ? error.message : "The PR list could not be rebuilt.",
        });
        void client.invalidateQueries({ queryKey: mergedKey, exact: true });
      }
    } finally {
      rebuildAbort.current = null;
    }
  }
  function stopRebuild() {
    rebuildAbort.current?.abort();
    setRun((current) => (current.status === "running" ? { ...current, stopping: true } : current));
  }
  const refused = refusal.data || denied(merged.error) || denied(stats.error);
  useEffect(() => {
    if (refused) setOpen(false);
  }, [refused]);
  if (refused)
    return embedded ? (
      <p role="status">Pull requests are unavailable. Reload the page to check access again.</p>
    ) : null;
  const pages = merged.data?.pages ?? [];
  const cursorRefused =
    pages.length > 0 &&
    merged.error instanceof ApiError &&
    merged.error.status === 400 &&
    merged.error.code === "invalid_input";
  const consistent = !cursorRefused && sameSnapshot(pages);
  const listError = merged.error instanceof ApiError ? merged.error : null;
  const readConflict =
    !merged.isFetchNextPageError &&
    listError !== null &&
    listError.status === 409 &&
    listError.code === "conflict";
  const marker = pages[0]?.refresh;
  // The latest step's reply is newer than a list read; a 409 without the flag is a capacity conflict.
  // A paused build is unfinished on the server; a failed step leaves the list's own flag.
  // A later read that shows a finished build overrides a paused run, so Continue goes away.
  // Only a list read that finished after the pause can end it; an older cached read cannot.
  const listSaysFinished =
    marker?.complete === true &&
    marker.building !== true &&
    run.status === "paused" &&
    merged.dataUpdatedAt >= run.settledAt;
  const paused = run.status === "paused" && !listSaysFinished;
  const building =
    run.status === "running" ||
    paused ||
    (run.status !== "failed" && (marker ? marker.building === true : listError?.building === true));
  const notBuilt = readConflict && !building && listError?.building === false;
  const buildingWithoutSnapshot = readConflict && building;
  // Never expose a mixed snapshot's rows or its continuation cursor.
  const prs =
    consistent && !readConflict
      ? [
          ...new Map(pages.flatMap((page) => page.items).map((pr) => [pr.url, pr])).values(),
        ].flatMap((pr) => {
          const parsed = parseHttpUrl(pr.url);
          return parsed ? [{ pr, parsed }] : [];
        })
      : [];
  const commits = [
    ...new Map(
      (stats.data?.pages ?? []).flatMap((page) => page.items).map((row) => [row.sha, row]),
    ).values(),
  ];
  const changed = cursorRefused || (pages.length > 1 && !consistent);
  const sourcesText =
    build?.progress != null
      ? ` · ${build.progress.sources_read.toLocaleString()} sources read`
      : "";
  function renderPrList() {
    if (merged.isPending) return <p role="status">Loading recorded PRs…</p>;
    if (notBuilt)
      return (
        <p role="status">
          This PR list has not been built yet.{" "}
          {canEditBoard(permissionLevel)
            ? "Use Rebuild PR list to build it."
            : "An Editor needs to build it."}
        </p>
      );
    // The build status above explains an unfinished first build.
    if (buildingWithoutSnapshot) return null;
    if (readConflict) {
      return (
        <div role="status" className="text-sm">
          The PR list is temporarily unavailable or has not been calculated. Retry the read; an
          Editor can rebuild it if needed.
          <Button
            variant="ghost"
            size="sm"
            disabled={run.status === "running" || merged.isFetching}
            onClick={() => void merged.refetch()}
          >
            Retry PR list
          </Button>
        </div>
      );
    }
    if (!consistent && pages.length > 0) {
      return (
        <div role="status" className="text-sm">
          {changed
            ? "This PR list needs to be reloaded. Reload it to start again."
            : "The recorded PR list is incomplete or unavailable. Reload it or ask an Editor to rebuild it."}
          <Button
            variant="outline"
            size="sm"
            disabled={merged.isFetching}
            onClick={() => void client.resetQueries({ queryKey: mergedKey, exact: true })}
          >
            Reload PR list
          </Button>
        </div>
      );
    }
    if (!consistent) return null;
    return (
      <>
        <p className="text-xs text-muted-foreground">
          {prs.length} visible {prs.length === 1 ? "PR" : "PRs"} loaded · Recorded{" "}
          {recordedDate(pages[0].refresh?.refreshed_at)}
        </p>
        {prs.length === 0 && (
          <p className="text-sm">No visible merged pull requests in these pages.</p>
        )}
        <ul className="divide-y divide-border/60 rounded-xl border border-border/60 bg-background">
          {prs.map(({ pr, parsed }) => (
            <li key={pr.url} className="px-2 py-3">
              <TicketPullRequestLink url={pr.url} parsed={parsed} compact />
              <p className="px-2 pb-2 text-xs text-muted-foreground">
                Recorded merge: {recordedDate(pr.merged_at)} · {pr.ticket_count} linked{" "}
                {pr.ticket_count === 1 ? "ticket" : "tickets"}
              </p>
            </li>
          ))}
        </ul>
        {pages.some((page) => page.unreadable > 0) && (
          <p className="text-xs text-muted-foreground">
            Some recorded PR entries could not be read and are excluded.
          </p>
        )}
        {merged.hasNextPage && (
          <Button
            variant="outline"
            size="sm"
            disabled={merged.isFetching}
            onClick={() => void merged.fetchNextPage()}
          >
            {merged.isFetchingNextPage ? "Loading…" : "Load more PRs"}
          </Button>
        )}
        <Button
          variant="ghost"
          size="sm"
          disabled={merged.isFetching}
          onClick={() => void client.resetQueries({ queryKey: mergedKey, exact: true })}
        >
          Reload PR list
        </Button>
      </>
    );
  }
  const content = (
    <>
      <section
        aria-label="Recorded merged pull requests"
        className="space-y-4 rounded-[16px] border border-border/60 bg-background p-4 shadow-sm"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-primary/5 text-primary">
              <GitPullRequestIcon aria-hidden className="size-4" />
            </span>
            <h3 className="text-sm font-medium">Merged pull requests</h3>
          </div>
          {canEditBoard(permissionLevel) &&
            (run.status === "running" ? (
              <div className="flex items-center gap-2">
                <Button variant="outline" size="sm" disabled>
                  Rebuilding…
                </Button>
                <Button variant="ghost" size="sm" disabled={run.stopping} onClick={stopRebuild}>
                  {run.stopping ? "Stopping…" : "Stop"}
                </Button>
              </div>
            ) : (
              <Button
                variant="outline"
                size="sm"
                disabled={merged.isFetching}
                onClick={() => void startRebuild()}
              >
                {building ? "Continue rebuild" : "Rebuild PR list"}
              </Button>
            ))}
        </div>
        {run.status === "failed" && (
          <p role="alert" className="text-sm">
            Rebuild failed: {run.message}.
            {consistent && pages.length > 0 ? " The previous list stays." : ""}
          </p>
        )}
        {paused && run.status === "paused" && (
          <p role="status" className="text-sm">
            {run.reason === "stopped"
              ? `Stopped after ${stepsLabel(run.steps)} — Continue`
              : `Paused after ${stepsLabel(run.steps)} — Continue`}
          </p>
        )}
        {building && !paused && (
          <p role="status" className="text-sm">
            Building the PR list{sourcesText}.
            {consistent && pages.length > 0 ? " Entries below are from the previous snapshot." : ""}
          </p>
        )}
        {merged.isError && !cursorRefused && !readConflict && (
          <div role="alert" className="text-sm">
            Could not update the PR list.
            {consistent ? " Any entries below are from the previous successful read." : ""}
            <Button
              variant="ghost"
              size="sm"
              disabled={run.status === "running" || merged.isFetching}
              onClick={() =>
                void (merged.isFetchNextPageError ? merged.fetchNextPage() : merged.refetch())
              }
            >
              Retry PR list
            </Button>
          </div>
        )}
        {renderPrList()}
      </section>
      <section
        aria-label="Recorded commit reports"
        className="space-y-4 rounded-[16px] border border-border/60 bg-background p-4 shadow-sm"
      >
        <div className="flex items-center gap-2">
          <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-primary/5 text-primary">
            <GitCommitHorizontalIcon aria-hidden className="size-4" />
          </span>
          <h3 className="text-sm font-medium">Commit line counts</h3>
        </div>
        <p className="text-xs text-muted-foreground">
          Caller-reported counts, independent of individual PRs. Normal counts exclude generated
          lines; raw counts include them.
        </p>
        {stats.isError && (
          <div role="alert" className="text-sm">
            Could not update commit reports. Previously loaded reports remain below.
            <Button
              variant="ghost"
              size="sm"
              disabled={stats.isFetching}
              onClick={() =>
                void (stats.isFetchNextPageError ? stats.fetchNextPage() : stats.refetch())
              }
            >
              Retry commit reports
            </Button>
          </div>
        )}
        {stats.isPending ? (
          <p role="status">Loading commit reports…</p>
        ) : commits.length === 0 ? (
          <p className="text-sm">No commit reports loaded.</p>
        ) : (
          <div className="overflow-x-auto rounded-xl border border-border/60">
            <table
              aria-label="Commit line counts"
              className="w-full text-left text-sm whitespace-nowrap tabular-nums"
            >
              <thead className="bg-muted/20 text-muted-foreground">
                <tr>
                  {["Commit", "Added", "Removed", "Raw added", "Raw removed", "Files"].map(
                    (label) => (
                      <th key={label} scope="col" className="px-3 py-2 font-medium">
                        {label}
                      </th>
                    ),
                  )}
                </tr>
              </thead>
              <tbody>
                {commits.map((row) => (
                  <tr key={row.sha} className="border-t border-border/60">
                    <th
                      scope="row"
                      title={row.sha}
                      className="px-3 py-3 font-mono text-xs font-normal"
                    >
                      {row.sha.slice(0, 12)}
                    </th>
                    {LINE_FIELDS.map((field) => (
                      <td key={field} className="px-3 py-3">
                        {row[field].toLocaleString()}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {stats.data?.pages.some((page) => page.unreadable > 0) && (
          <p className="text-xs text-muted-foreground">
            Some commit reports could not be read and are excluded.
          </p>
        )}
        {stats.hasNextPage && (
          <Button
            variant="outline"
            size="sm"
            disabled={stats.isFetching}
            onClick={() => void stats.fetchNextPage()}
          >
            {stats.isFetchingNextPage ? "Loading…" : "Load more commit reports"}
          </Button>
        )}
      </section>
    </>
  );
  if (embedded) return <div className="space-y-6">{content}</div>;
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button variant="ghost" size="xs">
          PR metrics · Beta
        </Button>
      </DialogTrigger>
      <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle>Recorded PR metrics · Beta</DialogTitle>
          <DialogDescription>
            Merged pull requests from recorded session and ticket activity, with separate commit
            reports.
          </DialogDescription>
        </DialogHeader>
        {content}
      </DialogContent>
    </Dialog>
  );
}
