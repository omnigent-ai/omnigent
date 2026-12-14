import { useEffect, useMemo, useRef, useState } from "react";
import { skipToken, useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { FileTree, useFileTree } from "@/components/file-tree/vendored";
import { FILE_TREE_THEME, WORKSPACE_FILE_TREE_CLASS } from "@/components/file-tree/fileTreeStyle";
import { Button } from "@/components/ui/button";
import { factoryKeys, getFactoryMemoryEntry, listFactoryMemoryEntries } from "@/lib/factoryApi";

export function FactoryProjectMemory({
  projectId,
  active,
}: {
  projectId: string;
  active: boolean;
}) {
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const queryClient = useQueryClient();
  useEffect(() => {
    if (!active) {
      void queryClient.cancelQueries({
        queryKey: factoryKeys.memoryEntries(projectId),
        exact: true,
      });
    }
  }, [active, projectId, queryClient]);
  const entries = useInfiniteQuery({
    queryKey: factoryKeys.memoryEntries(projectId),
    queryFn: ({ pageParam, signal }) => listFactoryMemoryEntries(projectId, pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_page_token ?? undefined,
    enabled: active,
    retry: false,
  });
  const entry = useQuery({
    queryKey: factoryKeys.memoryEntry(projectId, selectedPath),
    queryFn:
      selectedPath === null
        ? skipToken
        : ({ signal }) => getFactoryMemoryEntry(projectId, selectedPath, signal),
    enabled: active,
    retry: false,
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
  // The tree keeps its initial callback while later pages can move entries into folders.
  const currentEntries = useRef(treeEntries);
  currentEntries.current = treeEntries;
  const { model } = useFileTree({
    paths,
    initialExpansion: "closed",
    flattenEmptyDirectories: false,
    onSelectionChange: (selected) => {
      const path = selected.at(-1);
      const entryPath = path ? currentEntries.current.get(path) : undefined;
      if (entryPath) setSelectedPath(entryPath);
    },
  });
  const openMemoryPath = useRef(selectedPath);
  openMemoryPath.current = selectedPath;
  useEffect(() => {
    // Display paths can be reassigned when a later page occupies a synthetic name.
    for (const path of model.getSelectedPaths()) model.deselectPath(path);
    model.resetPaths(paths);
    const selectedRow = [...treeEntries].find(([, path]) => path === openMemoryPath.current);
    if (selectedRow) model.selectPath(selectedRow[0]);
  }, [model, paths, treeEntries]);

  return (
    <section
      aria-label="Project memory"
      className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto p-4"
    >
      <h2 className="text-lg font-medium">Memory</h2>
      <div className="grid min-h-0 flex-1 gap-4 md:grid-cols-[minmax(12rem,1fr)_minmax(0,2fr)]">
        <div className="flex min-h-0 flex-1 flex-col gap-3">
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
            // The tree is virtualized, so it needs a height of its own, also when stacked.
            <div className="flex min-h-64 flex-1 flex-col">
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
        <div className="min-w-0 overflow-y-auto rounded-md border border-border p-4">
          {selectedPath === null ? (
            <p className="text-sm text-muted-foreground">Select a memory to read it.</p>
          ) : (
            <>
              <h3 className="mb-3 text-sm font-medium break-all">{selectedPath}</h3>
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
            </>
          )}
        </div>
      </div>
    </section>
  );
}
