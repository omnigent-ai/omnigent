import { useEffect, useRef, useState, type AriaAttributes, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query";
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
    deleteDialog?: MemoryAttributes;
    cancelDelete?: MemoryAttributes;
  };
}

const CONTROL_NAMES: Record<MemoryControl, string> = {
  pathPrefix: "Path prefix",
  search: "Search memories",
  filter: "Filter",
  retryList: "Retry loading memories",
  selectPage: "Select all on this page",
  delete: "Delete selected memories",
  retryDetail: "Retry loading memory",
  previous: "Previous page",
  next: "Next page",
  confirmDelete: "Delete memories",
};

class MemoryPathExistsError extends Error {}

/** Browsing and mutations share state, while each scope owns its transport and copy. */
export function MemoryManager({
  scopeKey,
  operations,
  canEdit,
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

  const editable = useRef(canEdit);
  editable.current = canEdit;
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
    if (focusViewed && viewed && !editing) detailHeading.current?.focus();
  }, [focusViewed, viewed, editing, page.isSuccess, settled]);
  const comparePaths = (left: MemoryEntry, right: MemoryEntry) =>
    left.path < right.path ? -1 : left.path > right.path ? 1 : 0;
  const entries = sortByPath
    ? [...(page.data?.entries ?? [])].sort(comparePaths)
    : (page.data?.entries ?? []);
  const displayEntries = settled ? [...entries] : [];
  if (viewed && selectedPath !== undefined && !entries.some((entry) => entry.path === viewed)) {
    displayEntries.push({ path: viewed });
  }
  if (sortByPath) displayEntries.sort(comparePaths);
  const isSelected = (entry: MemoryEntry) => selected.get(entry.path) === (entry.entry_id ?? null);
  const allOnPage = entries.length > 0 && entries.every(isSelected);

  function viewPath(path: string) {
    setViewed(path);
    onSelectPath?.(path);
  }

  function editEntry(path: string) {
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
  function selectPage() {
    setSelected((previous) => {
      const next = new Map(previous);
      for (const entry of entries) {
        if (allOnPage) next.delete(entry.path);
        else next.set(entry.path, entry.entry_id ?? null);
      }
      return next;
    });
  }

  async function removeSelected() {
    if (busy || !canEdit) return;
    setBusy(true);
    setMessage(null);
    let result: MemoryDeleteResult;
    try {
      result = await operations.delete(selected, () => active.current && editable.current);
    } catch {
      result = { succeeded: 0, failed: [...selected.keys()] };
    }
    if (!active.current) return;
    const { succeeded, failed } = result;
    setSelected(new Map(failed.map((path) => [path, selected.get(path)!])));
    setViewed(null);
    if (selectedPath && selected.has(selectedPath) && !failed.includes(selectedPath)) {
      onSelectPath?.(null);
    }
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
  return (
    <>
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
      {(!settled || page.isPending) && <p className="mt-4 text-sm">Loading memories...</p>}
      {settled && page.isError && (
        <div className="mt-4 text-sm" role="alert">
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
      {((settled && page.data) || displayEntries.length > 0) && (
        <div className="mt-4">
          {settled && page.data && searching && !paginateSearch && (
            <p className="mb-2 text-sm text-muted-foreground">Top matches</p>
          )}
          {settled && page.data && canEdit && (
            <div className="flex flex-wrap items-center gap-3">
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  {...control("selectPage")}
                  checked={allOnPage}
                  disabled={!entries.length || busy}
                  onChange={selectPage}
                />
                Select all on this page
              </label>
              <span className="text-sm text-muted-foreground">
                {selected.size} selected across pages
              </span>
              <Button
                variant="destructive"
                size="sm"
                {...control("delete")}
                disabled={!selected.size || busy}
                onClick={() => setConfirm(true)}
              >
                Delete selected
              </Button>
            </div>
          )}
          {settled && page.data && entries.length === 0 && (
            <p className="mt-3 text-sm text-muted-foreground">No memories on this page.</p>
          )}
          <div {...attributes?.entries} className="mt-3 divide-y divide-border">
            {displayEntries.map((entry) => (
              <div
                key={entry.path}
                data-memory-row
                {...attributes?.row}
                className="flex items-start gap-3 py-3"
              >
                {canEdit && (
                  <Checkbox
                    {...attributes?.select}
                    aria-label={`Select ${entry.path}`}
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
                  {focusViewed ? (
                    <h3
                      ref={viewed === entry.path ? detailHeading : undefined}
                      tabIndex={-1}
                      className="break-all text-sm font-medium outline-none"
                    >
                      {entry.path}
                    </h3>
                  ) : (
                    <p className="break-all text-sm font-medium">{entry.path}</p>
                  )}
                  {entry.description && (
                    <p className="mt-1 break-words text-sm text-muted-foreground">
                      {entry.description}
                    </p>
                  )}
                  {viewed === entry.path && (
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
                  )}
                </div>
                <Button
                  variant="ghost"
                  size="sm"
                  {...attributes?.view}
                  aria-label="View memory"
                  aria-expanded={viewed === entry.path}
                  onClick={() => {
                    if (viewed === entry.path) setViewed(null);
                    else viewPath(entry.path);
                  }}
                >
                  {viewed === entry.path ? "Hide" : "View"}
                </Button>
                {canEdit && operations.save && (
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-label={`Edit ${entry.path}`}
                    disabled={busy}
                    onClick={() => editEntry(entry.path)}
                  >
                    Edit
                  </Button>
                )}
              </div>
            ))}
          </div>
          {settled && page.data && (!searching || paginateSearch) && (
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
        </div>
      )}
      {message && (!confirm || !keepDeleteDialogOnError) && (
        <p role="status" className="mt-3 text-sm">
          {message}
        </p>
      )}
      <Dialog
        open={confirm && canEdit}
        onOpenChange={(open) => {
          if (!busy) setConfirm(open);
        }}
      >
        <DialogContent {...attributes?.deleteDialog} showCloseButton={!busy}>
          <DialogHeader>
            <DialogTitle>Delete selected memories?</DialogTitle>
            <DialogDescription>
              Delete {selected.size} selected memories across pages? This cannot be undone.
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
                !canEdit ||
                !editing ||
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
                disabled={!editing?.path.trim() || (editing.existing && !edit.isSuccess)}
              >
                Save memory
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </>
  );
}
