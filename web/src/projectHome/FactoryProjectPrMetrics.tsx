import { useEffect, useState } from "react";
import { GitCommitHorizontalIcon, GitPullRequestIcon } from "lucide-react";
import {
  skipToken,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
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
  const rebuild = useMutation({
    mutationFn: () => rebuildFactoryMergedPrs(projectId),
    onMutate: () => client.cancelQueries({ queryKey: mergedKey, exact: true }),
    onSuccess: setBuild,
    onError: (error) => {
      if (denied(error)) refuse();
    },
    // Keep the last successful snapshot until its replacement can be read.
    onSettled: (_data, error) => {
      if (!denied(error)) void client.invalidateQueries({ queryKey: mergedKey, exact: true });
    },
  });
  const refused =
    refusal.data || denied(merged.error) || denied(stats.error) || denied(rebuild.error);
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
  const readConflict =
    !merged.isFetchNextPageError &&
    merged.error instanceof ApiError &&
    merged.error.status === 409 &&
    merged.error.code === "conflict";
  const marker = pages[0]?.refresh;
  const building = marker ? marker.building === true : build?.building === true;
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
  function rebuildLabel() {
    if (rebuild.isPending) return "Rebuilding…";
    return building ? "Continue rebuild" : "Rebuild PR list";
  }
  function renderPrList() {
    if (rebuild.isPending) return <p role="status">Rebuilding the recorded PR list…</p>;
    if (merged.isPending) return <p role="status">Loading recorded PRs…</p>;
    if (readConflict) {
      return (
        <p role="status">
          The PR list is temporarily unavailable or has not been calculated. Retry the read; an
          Editor can rebuild it if needed.
        </p>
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
          {canEditBoard(permissionLevel) && (
            <Button
              variant="outline"
              size="sm"
              disabled={rebuild.isPending || merged.isFetching}
              onClick={() => rebuild.mutate()}
            >
              {rebuildLabel()}
            </Button>
          )}
        </div>
        {rebuild.isError && (
          <p role="alert">Could not rebuild the PR list. You can retry the rebuild.</p>
        )}
        {building && (
          <p role="status" className="text-sm">
            Rebuild unfinished. Continue rebuild to publish the updated PR list. Any entries below
            are from the previous snapshot.
          </p>
        )}
        {merged.isError && !cursorRefused && (
          <div role="alert" className="text-sm">
            Could not update the PR list.
            {!readConflict && consistent
              ? " Any entries below are from the previous successful read."
              : ""}
            <Button
              variant="ghost"
              size="sm"
              disabled={rebuild.isPending || merged.isFetching}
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
