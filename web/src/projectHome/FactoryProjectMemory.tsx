import { useEffect, useMemo, useRef, useState } from "react";
import { XIcon } from "lucide-react";
import { skipToken, useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { FileTree, useFileTree } from "@/components/file-tree/vendored";
import { FILE_TREE_THEME, WORKSPACE_FILE_TREE_CLASS } from "@/components/file-tree/fileTreeStyle";
import { Button } from "@/components/ui/button";
import { factoryKeys, getFactoryMemoryEntry, listFactoryMemoryEntries } from "@/lib/factoryApi";
import { retryTransient } from "@/lib/queryRetry";

export function FactoryProjectMemory({
  projectId,
  selectedPath,
  onSelectPath,
  focusOnOpen,
  onClose,
}: {
  projectId: string;
  selectedPath: string | null;
  onSelectPath: (path: string) => void;
  focusOnOpen: boolean;
  onClose: () => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const entryHeading = useRef<HTMLHeadingElement>(null);
  const treeContainer = useRef<HTMLDivElement>(null);
  const [readingEntry, setReadingEntry] = useState(selectedPath !== null);
  const wasReadingEntry = useRef(readingEntry);
  const focusHeading = useRef(focusOnOpen);
  useEffect(() => {
    if (focusHeading.current) heading.current?.focus();
  }, []);
  const queryClient = useQueryClient();
  useEffect(
    () => () => {
      void queryClient.cancelQueries({
        queryKey: factoryKeys.memoryEntries(projectId),
        exact: true,
      });
    },
    [projectId, queryClient],
  );
  const entries = useInfiniteQuery({
    queryKey: factoryKeys.memoryEntries(projectId),
    queryFn: ({ pageParam, signal }) => listFactoryMemoryEntries(projectId, pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_page_token ?? undefined,
    retry: retryTransient(2),
  });
  const entry = useQuery({
    queryKey: factoryKeys.memoryEntry(projectId, selectedPath),
    queryFn:
      selectedPath === null
        ? skipToken
        : ({ signal }) => getFactoryMemoryEntry(projectId, selectedPath, signal),
    retry: retryTransient(2),
  });
  const treeEntries = useMemo(() => {
    const entryPaths =
      entries.data?.pages.flatMap((page) => page.entries.map(({ path }) => path.slice(1))) ?? [];
    const folders = new Set<string>();
    for (const path of entryPaths) {
      const segments = path.split("/");
      for (let depth = 1; depth < segments.length; depth++) {
        folders.add(segments.slice(0, depth).join("/"));
      }
    }
    const occupiedPaths = new Set([...entryPaths, ...folders]);
    return new Map(
      entryPaths.map((path) => {
        let treePath = path;
        if (folders.has(path)) {
          const label = `${path.split("/").at(-1)} (entry)`;
          treePath = `${path}/${label}`;
          for (let suffix = 2; occupiedPaths.has(treePath); suffix++) {
            treePath = `${path}/${label} ${suffix}`;
          }
        }
        return [treePath, `/${path}`];
      }),
    );
  }, [entries.data]);
  const paths = useMemo(() => [...treeEntries.keys()], [treeEntries]);
  const { model } = useFileTree({
    paths,
    initialExpansion: "closed",
    flattenEmptyDirectories: false,
  });
  useEffect(() => {
    if (readingEntry) entryHeading.current?.focus();
    else if (wasReadingEntry.current) {
      treeContainer.current
        ?.querySelector<HTMLButtonElement>('[role="treeitem"][aria-selected="true"]')
        ?.focus();
    }
    wasReadingEntry.current = readingEntry;
  }, [readingEntry, selectedPath]);
  const openMemoryPath = useRef(selectedPath);
  openMemoryPath.current = selectedPath;
  const restoreExpansion = useRef(true);
  useEffect(() => {
    // Display paths can be reassigned when a later page occupies a synthetic name.
    const selectedRow = [...treeEntries].find(([, path]) => path === openMemoryPath.current);
    const selectedFolders = selectedRow?.[0].split("/").slice(0, -1);
    for (const path of model.getSelectedPaths()) model.deselectPath(path);
    model.resetPaths(paths, {
      initialExpandedPaths: restoreExpansion.current
        ? selectedFolders?.map((_, index) => selectedFolders.slice(0, index + 1).join("/"))
        : undefined,
    });
    restoreExpansion.current = false;
    if (selectedRow) {
      model.selectPath(selectedRow[0]);
      model.focusPath(selectedRow[0]);
    }
  }, [model, paths, treeEntries]);

  return (
    <section aria-label="Project memory" className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex min-h-16 shrink-0 items-center gap-2 border-b px-4 py-3">
        <h2 ref={heading} tabIndex={-1} className="mr-auto text-base font-medium outline-none">
          Memory
        </h2>
        <Button size="icon-sm" variant="ghost" aria-label="Close memory" onClick={onClose}>
          <XIcon className="size-4" />
        </Button>
      </header>
      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto p-4">
        <div
          hidden={readingEntry}
          className={readingEntry ? "hidden" : "flex min-h-0 flex-1 flex-col gap-3"}
        >
          {entries.isPending && (
            <p role="status" className="text-sm text-muted-foreground">
              Loading memories…
            </p>
          )}
          {entries.isError && (
            <div role="alert" className="text-sm text-destructive">
              <p>Couldn’t load memories. Try again.</p>
              <Button
                variant="outline"
                size="sm"
                onClick={() =>
                  void (entries.isFetchNextPageError ? entries.fetchNextPage() : entries.refetch())
                }
              >
                Retry memories
              </Button>
            </div>
          )}
          {entries.isSuccess && paths.length === 0 && !entries.hasNextPage && (
            <p className="text-sm text-muted-foreground">No memories yet</p>
          )}
          {paths.length > 0 && (
            // Native button clicks also reopen the already selected row from the keyboard.
            <div
              ref={treeContainer}
              className="flex min-h-64 flex-1 flex-col"
              onClick={(event) => {
                if (
                  !(event.target instanceof Element) ||
                  !event.target.closest('[role="treeitem"]')
                )
                  return;
                const path = model.getFocusedPath();
                const entryPath = path ? treeEntries.get(path) : undefined;
                if (entryPath) {
                  onSelectPath(entryPath);
                  setReadingEntry(true);
                }
              }}
            >
              <FileTree
                model={model}
                aria-label="Memory entries"
                className={WORKSPACE_FILE_TREE_CLASS}
                style={{ ...FILE_TREE_THEME, flex: 1, minHeight: 0 }}
              />
            </div>
          )}
          {entries.hasNextPage && (
            <Button
              variant="outline"
              size="sm"
              className="self-start"
              disabled={entries.isFetching}
              onClick={() => void entries.fetchNextPage()}
            >
              {entries.isFetchingNextPage ? "Loading…" : "Load more"}
            </Button>
          )}
        </div>
        {readingEntry && selectedPath !== null && (
          <div className="min-w-0">
            <Button
              variant="ghost"
              size="sm"
              className="mb-3"
              onClick={() => setReadingEntry(false)}
            >
              ← Memory
            </Button>
            <h3
              ref={entryHeading}
              tabIndex={-1}
              className="mb-3 text-sm font-medium break-all outline-none"
            >
              {selectedPath}
            </h3>
            {entry.isPending && (
              <p role="status" className="text-sm text-muted-foreground">
                Loading memory…
              </p>
            )}
            {entry.isError ? (
              <div role="alert" className="text-sm text-destructive">
                <p>Couldn’t load this memory. Try again.</p>
                <Button variant="outline" size="sm" onClick={() => void entry.refetch()}>
                  Retry memory
                </Button>
              </div>
            ) : (
              entry.data && (
                <pre className="text-sm whitespace-pre-wrap wrap-anywhere">{entry.data.text}</pre>
              )
            )}
          </div>
        )}
      </div>
    </section>
  );
}
