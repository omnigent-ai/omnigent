import { Fragment, useEffect, useRef, useState, type AriaAttributes, type ReactNode } from "react";
import { ChevronRightIcon, FileTextIcon, FolderIcon } from "lucide-react";
import {
  useInfiniteQuery,
  useIsFetching,
  useMutation,
  useQuery,
  useQueryClient,
  type InfiniteData,
  type QueryKey,
} from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/apiError";
import { cn } from "@/lib/utils";

export interface MemoryEntry {
  entry_id?: string | null;
  path: string;
  description?: string | null;
}

export interface MemoryPage {
  entries: MemoryEntry[];
  next_page_token: string | null;
}

export interface MemoryDeleteResult {
  succeeded: number;
  failed: string[];
}

interface PageRequest {
  pageToken: string | null;
  signal: AbortSignal;
}

export interface MemoryOperations {
  list: (request: PageRequest & { prefix: string }) => Promise<MemoryPage>;
  read: (path: string, signal: AbortSignal) => Promise<MemoryEntry & { content: string }>;
  search?: (request: PageRequest & { query: string }) => Promise<MemoryPage>;
  delete: (
    selected: ReadonlyMap<string, string | null>,
    isActive: () => boolean,
  ) => Promise<MemoryDeleteResult>;
  save?: (path: string, content: string) => Promise<unknown>;
}

type MemoryControl =
  | "pathPrefix"
  | "search"
  | "filter"
  | "retryList"
  | "selectPage"
  | "delete"
  | "retryDetail"
  | "previous"
  | "next"
  | "confirmDelete";
type MemoryAttributes = AriaAttributes & { [attribute: `data-${string}`]: string | boolean };

export interface MemoryManagerProps {
  scopeKey: QueryKey;
  operations: MemoryOperations;
  canEdit: boolean;
  canEditPath?: (path: string) => boolean;
  paginateSearch?: boolean;
  searchMaxLength?: number;
  selectedPath?: string | null;
  onSelectPath?: (path: string | null) => void;
  focusViewed?: boolean;
  sortByPath?: boolean;
  keepDeleteDialogOnError?: boolean;
  slots?: {
    before?: ReactNode;
    after?: ReactNode;
    /** Reserved for scopes that support reviewing proposed memories. */
    proposed?: ReactNode;
  };
  attributes?: {
    control?: (part: MemoryControl) => MemoryAttributes;
    entries?: MemoryAttributes;
    row?: MemoryAttributes;
    select?: MemoryAttributes;
    view?: MemoryAttributes;
    /** A folder's toggle, retry and load-more buttons, each named by its folder. */
    folder?: MemoryAttributes;
    retryFolder?: MemoryAttributes;
    moreInFolder?: MemoryAttributes;
    deleteDialog?: MemoryAttributes;
    cancelDelete?: MemoryAttributes;
  };
}

const CONTROL_NAMES: Record<MemoryControl, string> = {
  pathPrefix: "Path prefix",
  search: "Search memories",
  filter: "Filter",
  retryList: "Retry loading memories",
  selectPage: "Select all shown",
  delete: "Delete selected memories",
  retryDetail: "Retry loading memory",
  previous: "Previous page",
  next: "Next page",
  confirmDelete: "Delete memories",
};

class MemoryPathExistsError extends Error {}

interface MemoryLevel {
  folders: { path: string; name: string }[];
  entries: { entry: MemoryEntry; name: string }[];
}

/**
 * The folders and entries directly inside `folder` (`""` for the root), built from `/` path
 * segments. Each path shows once; `folder`'s own entry shows only when `includeFolderEntry`.
 */
function memoryLevel(
  entries: readonly MemoryEntry[],
  folder: string,
  includeFolderEntry: boolean,
): MemoryLevel {
  const folders = new Map<string, string>();
  const leaves = new Map<string, { entry: MemoryEntry; name: string }>();
  for (const entry of entries) {
    if (entry.path === folder) {
      if (includeFolderEntry) leaves.set(entry.path, { entry, name: folder.split("/").at(-1)! });
      continue;
    }
    let rest = "";
    if (folder === "") rest = entry.path.replace(/^\//, "");
    else if (entry.path.startsWith(`${folder}/`)) rest = entry.path.slice(folder.length + 1);
    const [name, ...deeper] = rest.split("/");
    if (!name) continue;
    if (deeper.length > 0) folders.set(`${folder}/${name}`, name);
    else leaves.set(entry.path, { entry, name });
  }
  const byName = (left: { name: string }, right: { name: string }) =>
    left.name < right.name ? -1 : left.name > right.name ? 1 : 0;
  return {
    folders: [...folders].map(([path, name]) => ({ path, name })).sort(byName),
    entries: [...leaves.values()].sort(byName),
  };
}

/**
 * Whether an open folder shows its own entry: only when the level above, which would show it,
 * lacks it. Listings come in key order, so that level may miss what the folder's listing returns.
 */
function showsOwnEntry(parentEntries: readonly MemoryEntry[], folder: string): boolean {
  return !parentEntries.some((entry) => entry.path === folder);
}

/**
 * The entries whose rows show, in the tree's order: those in each open folder, then `folder`'s
 * own. `openFolderEntries` gives an open folder's loaded entries and `null` for a closed one.
 */
function shownEntries(
  folder: string,
  entries: readonly MemoryEntry[],
  includeFolderEntry: boolean,
  openFolderEntries: (path: string) => readonly MemoryEntry[] | null,
): MemoryEntry[] {
  const level = memoryLevel(entries, folder, includeFolderEntry);
  return [
    ...level.folders.flatMap(({ path }) => {
      const loaded = openFolderEntries(path);
      return loaded
        ? shownEntries(
            path,
            [...entries, ...loaded],
            showsOwnEntry(entries, path),
            openFolderEntries,
          )
        : [];
    }),
    ...level.entries.map(({ entry }) => entry),
  ];
}

interface MemoryTree {
  /** Folder listings live under the page key, so saves and deletes refresh them too. */
  queryKey: QueryKey;
  list: MemoryOperations["list"];
  expanded: ReadonlySet<string>;
  toggle: (path: string) => void;
  attributes: MemoryManagerProps["attributes"];
  renderEntry: (entry: MemoryEntry, name: string) => ReactNode;
}

function MemoryTreeLevel({
  folder,
  entries,
  includeFolderEntry = false,
  tree,
}: {
  folder: string;
  entries: readonly MemoryEntry[];
  includeFolderEntry?: boolean;
  tree: MemoryTree;
}) {
  const level = memoryLevel(entries, folder, includeFolderEntry);
  return (
    <ul className="flex flex-col">
      {level.folders.map(({ path, name }) => (
        <MemoryTreeFolder
          key={`folder:${path}`}
          path={path}
          name={name}
          known={entries}
          tree={tree}
        />
      ))}
      {level.entries.map(({ entry, name }) => (
        <Fragment key={`entry:${entry.path}`}>{tree.renderEntry(entry, name)}</Fragment>
      ))}
    </ul>
  );
}

/**
 * Expanding a folder lists it by prefix, so its entries on root pages not yet loaded show too.
 * Each folder loads once per mount; a save or delete refreshes the ones loaded.
 */
function MemoryTreeFolder({
  path,
  name,
  known,
  tree,
}: {
  path: string;
  name: string;
  known: readonly MemoryEntry[];
  tree: MemoryTree;
}) {
  const open = tree.expanded.has(path);
  const listing = useInfiniteQuery({
    queryKey: [...tree.queryKey, path],
    queryFn: ({ pageParam, signal }) => tree.list({ prefix: path, pageToken: pageParam, signal }),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_page_token ?? undefined,
    enabled: open,
    staleTime: Infinity,
  });
  const loaded = listing.data?.pages.flatMap((page) => page.entries) ?? [];
  return (
    <li {...tree.attributes?.row}>
      <button
        type="button"
        {...tree.attributes?.folder}
        aria-expanded={open}
        className="flex w-full min-w-0 items-center gap-1.5 rounded px-1 py-1 text-left text-sm hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring"
        onClick={() => tree.toggle(path)}
      >
        <ChevronRightIcon
          aria-hidden
          className={cn("size-4 shrink-0 text-muted-foreground", open && "rotate-90")}
        />
        <FolderIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
        <span className="truncate">{name}</span>
      </button>
      {open && (
        <div className="ml-3 border-l border-border pl-2">
          {listing.isPending && (
            <p className="py-1 text-sm text-muted-foreground">Loading {name}...</p>
          )}
          {listing.isError && (
            <p role="alert" className="py-1 text-sm">
              Could not load {name}.{" "}
              <Button
                variant="ghost"
                size="sm"
                {...tree.attributes?.retryFolder}
                aria-label={`Retry loading ${name}`}
                onClick={() =>
                  void (listing.isFetchNextPageError ? listing.fetchNextPage() : listing.refetch())
                }
              >
                Retry
              </Button>
            </p>
          )}
          <MemoryTreeLevel
            folder={path}
            entries={[...known, ...loaded]}
            includeFolderEntry={showsOwnEntry(known, path)}
            tree={tree}
          />
          {listing.hasNextPage && (
            <Button
              variant="ghost"
              size="sm"
              {...tree.attributes?.moreInFolder}
              aria-label={`Load more in ${name}`}
              disabled={listing.isFetching}
              onClick={() => void listing.fetchNextPage()}
            >
              Load more
            </Button>
          )}
        </div>
      )}
    </li>
  );
}

/** Tells one mount's folder listings from another's, so each mount reads its folders afresh. */
let memoryManagerMounts = 0;

/** Browsing and mutations share state, while each scope owns its transport and copy. */
export function MemoryManager({
  scopeKey,
  operations,
  canEdit,
  canEditPath,
  paginateSearch = false,
  searchMaxLength = 1000,
  selectedPath,
  onSelectPath,
  focusViewed = false,
  sortByPath = false,
  keepDeleteDialogOnError = false,
  slots,
  attributes,
}: MemoryManagerProps) {
  const client = useQueryClient();
  const baseKey = scopeKey;
  const searchAvailable = operations.search !== undefined;
  const control = (part: MemoryControl) => ({
    "aria-label": CONTROL_NAMES[part],
    ...attributes?.control?.(part),
  });
  const [tokens, setTokens] = useState<(string | null)[]>([null]);
  const [pageIndex, setPageIndex] = useState(0);
  const [prefixInput, setPrefixInput] = useState("");
  const [prefix, setPrefix] = useState("");
  const [selected, setSelected] = useState<Map<string, string | null>>(() => new Map());
  const [viewed, setViewed] = useState<string | null>(selectedPath ?? null);
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set());
  const [mount] = useState(() => ++memoryManagerMounts);
  const folderKey: QueryKey = [...baseKey, "page", "folder", mount];
  // Re-render when a folder listing lands, so the rows counted as shown stay current.
  useIsFetching({ queryKey: folderKey });
  const active = useRef(true);
  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);
  useEffect(() => {
    if (!searchAvailable) return;
    const next = prefixInput.trim();
    if (!next) {
      setPrefix("");
      return;
    }
    const timer = setTimeout(() => setPrefix(next), 400);
    return () => clearTimeout(timer);
  }, [prefixInput, searchAvailable]);

  const mayEdit = (path: string) => canEdit && (canEditPath?.(path) ?? true);
  const editable = useRef(mayEdit);
  editable.current = mayEdit;
  const writableSelected = new Map([...selected].filter(([path]) => mayEdit(path)));
  const detailHeading = useRef<HTMLHeadingElement>(null);
  const [editing, setEditing] = useState<{ path: string; existing: boolean } | null>(null);
  const [draft, setDraft] = useState<string | null>(null);
  useEffect(() => {
    if (selectedPath !== undefined) setViewed(selectedPath);
  }, [selectedPath]);

  const searching = searchAvailable && prefix !== "" && !prefix.startsWith("/");
  const settled = !searchAvailable || prefixInput.trim() === prefix;
  const page = useQuery({
    queryKey: [...baseKey, "page", searching ? "search" : "list", prefix, tokens[pageIndex]],
    enabled: settled,
    queryFn: ({ signal }) =>
      searching
        ? operations.search!({ query: prefix, pageToken: tokens[pageIndex], signal })
        : operations.list({ prefix, pageToken: tokens[pageIndex], signal }),
  });
  const detailPath = editing?.existing ? editing.path : viewed;
  const detail = useQuery({
    queryKey: [...baseKey, "entry", detailPath],
    enabled: detailPath !== null && !editing?.existing,
    queryFn: ({ signal }) => operations.read(detailPath!, signal),
  });
  const edit = useMutation({
    mutationFn: (path: string) => operations.read(path, new AbortController().signal),
  });
  useEffect(() => {
    if (!viewed || editing) return;
    if (focusViewed) detailHeading.current?.focus();
    // Stacked on a narrow screen, the text shows below the list.
    else detailHeading.current?.scrollIntoView({ block: "nearest" });
  }, [focusViewed, viewed, editing]);
  const comparePaths = (left: MemoryEntry, right: MemoryEntry) =>
    left.path < right.path ? -1 : left.path > right.path ? 1 : 0;
  const entries = sortByPath
    ? [...(page.data?.entries ?? [])].sort(comparePaths)
    : (page.data?.entries ?? []);
  const isSelected = (entry: MemoryEntry) => selected.get(entry.path) === (entry.entry_id ?? null);
  const rootFolder = prefix.replace(/\/+$/, "");
  const shown = searching
    ? entries
    : shownEntries(rootFolder, entries, true, (path) =>
        expanded.has(path)
          ? (client
              .getQueryData<InfiniteData<MemoryPage>>([...folderKey, path])
              ?.pages.flatMap((loaded) => loaded.entries) ?? [])
          : null,
      );
  const writableShown = shown.filter((entry) => mayEdit(entry.path));
  const allShown = writableShown.length > 0 && writableShown.every(isSelected);

  function viewPath(path: string) {
    setViewed(path);
    onSelectPath?.(path);
  }

  function editEntry(path: string) {
    if (!mayEdit(path)) return;
    viewPath(path);
    setDraft(null);
    save.reset();
    setEditing({ path, existing: true });
    edit.mutate(path);
  }

  const save = useMutation({
    mutationFn: async ({
      path,
      content,
      existing,
    }: {
      path: string;
      content: string;
      existing: boolean;
    }) => {
      if (!existing) {
        const entry = await operations.read(path, new AbortController().signal).catch((error) => {
          if (error instanceof ApiError && error.status === 404) return null;
          throw error;
        });
        if (entry !== null)
          throw new MemoryPathExistsError(
            "A memory already exists at this path. Open it and choose Edit to change it.",
          );
      }
      return operations.save!(path, content);
    },
    onSuccess: async (_, { path }) => {
      await Promise.all([
        client.invalidateQueries({ queryKey: [...baseKey, "page"] }),
        client.invalidateQueries({ queryKey: [...baseKey, "entry", path], exact: true }),
      ]);
      if (!active.current) return;
      viewPath(path);
      setEditing(null);
    },
  });
  function selectShown() {
    setSelected((previous) => {
      const next = new Map(previous);
      for (const entry of writableShown) {
        if (allShown) next.delete(entry.path);
        else next.set(entry.path, entry.entry_id ?? null);
      }
      return next;
    });
  }

  async function removeSelected() {
    if (busy || !writableSelected.size) return;
    setBusy(true);
    setMessage(null);
    let result: MemoryDeleteResult;
    try {
      result = await operations.delete(
        writableSelected,
        () =>
          active.current && [...writableSelected.keys()].every((path) => editable.current(path)),
      );
    } catch {
      result = { succeeded: 0, failed: [...writableSelected.keys()] };
    }
    if (!active.current) return;
    const { succeeded, failed } = result;
    // Clear only what the delete removed. Selected rows that turned read-only were never sent.
    const removed = new Set([...writableSelected.keys()].filter((path) => !failed.includes(path)));
    setSelected((current) => new Map([...current].filter(([path]) => !removed.has(path))));
    if (viewed !== null && removed.has(viewed)) setViewed(null);
    if (selectedPath && removed.has(selectedPath)) onSelectPath?.(null);
    setTokens([null]);
    setPageIndex(0);
    await Promise.all([
      client.invalidateQueries({ queryKey: [...baseKey, "page"] }),
      client.invalidateQueries({ queryKey: [...baseKey, "entry"] }),
    ]);
    if (!active.current) return;
    setMessage(
      failed.length
        ? `${succeeded} removed or already absent. ${failed.length} could not be deleted; they remain selected for retry.`
        : `${succeeded} removed or already absent.`,
    );
    setConfirm(failed.length > 0 && keepDeleteDialogOnError);
    setBusy(false);
  }
  const tree: MemoryTree = {
    queryKey: folderKey,
    list: operations.list,
    expanded,
    toggle: (path) =>
      setExpanded((current) => {
        const next = new Set(current);
        if (!next.delete(path)) next.add(path);
        return next;
      }),
    attributes,
    renderEntry: (entry, name) => (
      <li data-memory-row {...attributes?.row} className="flex items-start gap-2">
        {mayEdit(entry.path) && (
          <Checkbox
            {...attributes?.select}
            aria-label={`Select ${entry.path}`}
            className="mt-1.5"
            checked={isSelected(entry)}
            disabled={busy}
            onCheckedChange={(checked) =>
              setSelected((previous) => {
                const next = new Map(previous);
                if (checked === true) next.set(entry.path, entry.entry_id ?? null);
                else next.delete(entry.path);
                return next;
              })
            }
          />
        )}
        <div className="min-w-0 flex-1">
          <button
            type="button"
            {...attributes?.view}
            aria-pressed={viewed === entry.path}
            className={cn(
              "flex w-full min-w-0 items-start gap-1.5 rounded px-1 py-1 text-left text-sm hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring",
              viewed === entry.path && "bg-muted font-medium",
            )}
            onClick={() => {
              if (viewed === entry.path) setViewed(null);
              else viewPath(entry.path);
            }}
          >
            <FileTextIcon aria-hidden className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
            <span className="min-w-0 break-all">{name}</span>
          </button>
          {entry.description && (
            <p className="truncate pl-7 text-xs text-muted-foreground">{entry.description}</p>
          )}
        </div>
      </li>
    ),
  };
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      {slots?.before}
      <form
        className="mt-4 flex flex-wrap items-end gap-2"
        onSubmit={(event) => {
          event.preventDefault();
          setTokens([null]);
          setPageIndex(0);
          setViewed(null);
          if (!searchAvailable) setPrefix(prefixInput.trim());
        }}
      >
        <label className="flex flex-col gap-1 text-sm">
          {searchAvailable ? "Search memories" : "Path prefix"}
          <input
            {...control(searchAvailable ? "search" : "pathPrefix")}
            className="rounded border border-input bg-background px-2 py-1"
            value={prefixInput}
            onChange={(event) => {
              const value = event.target.value;
              setPrefixInput(value);
              if (searchAvailable || !value.trim()) {
                setTokens([null]);
                setPageIndex(0);
                setViewed(null);
              }
              if (!value.trim()) setPrefix("");
            }}
            placeholder={searchAvailable ? "Search or enter /path" : "/projects"}
            maxLength={searchAvailable ? searchMaxLength : undefined}
            disabled={busy}
          />
        </label>
        {!searchAvailable && (
          <Button {...control("filter")} type="submit" variant="outline" size="sm" disabled={busy}>
            Filter
          </Button>
        )}
      </form>
      <div className="@container mt-4 flex min-h-0 flex-1 flex-col">
        <div className="grid min-h-0 flex-1 content-start gap-4 overflow-y-auto @2xl:grid-cols-[minmax(0,2fr)_minmax(0,3fr)] @2xl:grid-rows-[minmax(0,1fr)] @2xl:overflow-hidden">
          <div className="min-w-0 @2xl:overflow-y-auto">
            {(!settled || page.isPending) && <p className="text-sm">Loading memories...</p>}
            {settled && page.isError && (
              <div className="text-sm" role="alert">
                Could not load memories.{" "}
                <Button
                  variant="ghost"
                  size="sm"
                  {...control("retryList")}
                  onClick={() => void page.refetch()}
                >
                  Retry
                </Button>
              </div>
            )}
            {settled && page.data && (
              <>
                {searching && !paginateSearch && (
                  <p className="mb-2 text-sm text-muted-foreground">Top matches</p>
                )}
                {canEdit && (
                  <div className="flex flex-wrap items-center gap-3">
                    <label className="flex items-center gap-2 text-sm">
                      <input
                        type="checkbox"
                        {...control("selectPage")}
                        checked={allShown}
                        disabled={!writableShown.length || busy}
                        onChange={selectShown}
                      />
                      Select all shown
                    </label>
                    <span className="text-sm text-muted-foreground">
                      {writableSelected.size} selected across pages
                    </span>
                    <Button
                      variant="destructive"
                      size="sm"
                      {...control("delete")}
                      disabled={!writableSelected.size || busy}
                      onClick={() => setConfirm(true)}
                    >
                      Delete selected
                    </Button>
                  </div>
                )}
                {entries.length === 0 && (
                  <p className="mt-3 text-sm text-muted-foreground">No memories on this page.</p>
                )}
                <div {...attributes?.entries} className="mt-3">
                  {searching ? (
                    <ul className="flex flex-col">
                      {entries.map((entry) => (
                        <Fragment key={entry.path}>{tree.renderEntry(entry, entry.path)}</Fragment>
                      ))}
                    </ul>
                  ) : (
                    <MemoryTreeLevel
                      folder={rootFolder}
                      entries={entries}
                      includeFolderEntry
                      tree={tree}
                    />
                  )}
                </div>
                {(!searching || paginateSearch) && (
                  <div className="mt-3 flex flex-wrap gap-2">
                    <Button
                      variant="outline"
                      size="sm"
                      {...control("previous")}
                      disabled={pageIndex === 0 || busy}
                      onClick={() => {
                        setViewed(null);
                        setPageIndex(pageIndex - 1);
                      }}
                    >
                      Previous
                    </Button>
                    <Button
                      variant="outline"
                      size="sm"
                      {...control("next")}
                      disabled={!page.data.next_page_token || busy}
                      onClick={() => {
                        setViewed(null);
                        setTokens([...tokens.slice(0, pageIndex + 1), page.data.next_page_token]);
                        setPageIndex(pageIndex + 1);
                      }}
                    >
                      Next
                    </Button>
                  </div>
                )}
              </>
            )}
          </div>
          <div className="min-w-0 @2xl:overflow-y-auto">
            {viewed === null ? (
              <p className="hidden text-sm text-muted-foreground @2xl:block">
                Choose a memory to read it here.
              </p>
            ) : (
              <>
                <div className="flex items-start gap-2">
                  <h3
                    ref={detailHeading}
                    tabIndex={-1}
                    className="min-w-0 flex-1 break-all text-sm font-medium outline-none"
                  >
                    {viewed}
                  </h3>
                  {mayEdit(viewed) && operations.save && (
                    <Button
                      variant="outline"
                      size="sm"
                      aria-label={`Edit ${viewed}`}
                      disabled={busy}
                      onClick={() => editEntry(viewed)}
                    >
                      Edit
                    </Button>
                  )}
                </div>
                <div className="mt-2 text-sm">
                  {detail.isPending && <p>Loading memory...</p>}
                  {detail.isError && (
                    <p role="alert">
                      Could not load memory.{" "}
                      <Button
                        variant="ghost"
                        size="sm"
                        {...control("retryDetail")}
                        onClick={() => void detail.refetch()}
                      >
                        Retry
                      </Button>
                    </p>
                  )}
                  {detail.data && (
                    <pre className="whitespace-pre-wrap break-words font-sans">
                      {detail.data.content}
                    </pre>
                  )}
                </div>
              </>
            )}
          </div>
        </div>
      </div>
      {message && (!confirm || !keepDeleteDialogOnError) && (
        <p role="status" className="mt-3 text-sm">
          {message}
        </p>
      )}
      <Dialog
        open={confirm && canEdit && writableSelected.size > 0}
        onOpenChange={(open) => {
          if (!busy) setConfirm(open);
        }}
      >
        <DialogContent {...attributes?.deleteDialog} showCloseButton={!busy}>
          <DialogHeader>
            <DialogTitle>Delete selected memories?</DialogTitle>
            <DialogDescription>
              Delete {writableSelected.size} selected memories across pages? This cannot be undone.
            </DialogDescription>
          </DialogHeader>
          {message && keepDeleteDialogOnError && (
            <p role="status" className="text-sm">
              {message}
            </p>
          )}
          <DialogFooter>
            <Button
              variant="ghost"
              {...attributes?.cancelDelete}
              disabled={busy}
              onClick={() => setConfirm(false)}
            >
              Cancel
            </Button>
            <Button
              variant="destructive"
              {...control("confirmDelete")}
              loading={busy}
              onClick={() => void removeSelected()}
            >
              Delete memories
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {canEdit && operations.save && (
        <Button
          variant="outline"
          size="sm"
          className="mt-3"
          disabled={busy}
          onClick={() => {
            setEditing({ path: "", existing: false });
            setDraft("");
            save.reset();
          }}
        >
          New memory
        </Button>
      )}
      {slots?.after}
      {slots?.proposed}
      <Dialog
        open={editing !== null && canEdit}
        onOpenChange={(open) => {
          if (!open && !save.isPending) setEditing(null);
        }}
      >
        <DialogContent showCloseButton={!save.isPending}>
          <DialogHeader>
            <DialogTitle>{editing?.existing ? "Edit memory" : "New memory"}</DialogTitle>
            <DialogDescription>Save a memory at its absolute path.</DialogDescription>
          </DialogHeader>
          <form
            className="flex flex-col gap-3"
            onSubmit={(event) => {
              event.preventDefault();
              if (
                !editing ||
                !mayEdit(editing.path) ||
                !editing.path.trim() ||
                save.isPending ||
                (editing.existing && !edit.isSuccess)
              )
                return;
              save.mutate({
                path: editing.path,
                content: draft ?? edit.data?.content ?? "",
                existing: editing.existing,
              });
            }}
          >
            <label className="flex flex-col gap-1 text-sm">
              Path
              <Input
                value={editing?.path ?? ""}
                readOnly={editing?.existing}
                disabled={save.isPending}
                placeholder="/project/notes"
                onChange={(event) => {
                  if (editing && !editing.existing)
                    setEditing({ ...editing, path: event.target.value });
                }}
              />
            </label>
            {editing?.existing && edit.isPending && <p>Loading memory...</p>}
            {editing?.existing && edit.isError && (
              <p role="alert">
                Could not load memory.{" "}
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => edit.mutate(editing.path)}
                >
                  Retry
                </Button>
              </p>
            )}
            <label className="flex flex-col gap-1 text-sm">
              Text
              <Textarea
                className="min-h-48"
                value={draft ?? (editing?.existing ? (edit.data?.content ?? "") : "")}
                disabled={save.isPending || (editing?.existing && !edit.isSuccess)}
                onChange={(event) => setDraft(event.target.value)}
              />
            </label>
            {save.isError && (
              <p role="alert" className="text-sm">
                {save.error instanceof MemoryPathExistsError
                  ? save.error.message
                  : "Could not save memory. Your changes are still here; try again."}
              </p>
            )}
            <DialogFooter>
              <Button
                type="button"
                variant="ghost"
                disabled={save.isPending}
                onClick={() => setEditing(null)}
              >
                Cancel
              </Button>
              <Button
                type="submit"
                loading={save.isPending}
                disabled={
                  !editing?.path.trim() ||
                  !mayEdit(editing.path) ||
                  (editing.existing && !edit.isSuccess)
                }
              >
                Save memory
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
