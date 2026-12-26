import { memo, useMemo, useRef, useState, type ReactNode, type RefObject } from "react";
import { ChevronDown, ChevronRight, GitBranch } from "lucide-react";
import { RunnerOfflineError, type WorkspaceChangedFile } from "@/hooks/useWorkspaceChangedFiles";
import { RunnerAsleepHint } from "./RunnerAsleepHint";
import { cn } from "@/lib/utils";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  ROW_ACTION_SIZE_CLASS,
  ROW_META_SLOT_CLASS,
  ROW_STATUS_SLOT_CLASS,
  formatBytes,
  gitStatusLabel,
  gitStatusLetter,
} from "./fileStatusUtils";
import { CopyPathButton } from "./CopyPathButton";
import { FileDownloadButton } from "./FileDownloadButton";
import { useRevealMenu } from "./RevealInFileManager";
import { FileEditedTime } from "./FileEditedTime";
import { FileRowTooltip } from "./FileRowTooltip";
import {
  type VirtualRowPlacement,
  VirtualSessionRows,
  virtualRowStyle,
} from "./VirtualSessionRows";
import { WorkspaceFileIcon } from "./WorkspaceFileIcon";

export type { ChangedSort } from "@/lib/changedSort";
import type { ChangedSort } from "@/lib/changedSort";

type ChangedStageFilter = "all" | "staged" | "unstaged";

function fileExtension(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
}

/**
 * Minimal file shape the comparator needs. Both `WorkspaceChangedFile`
 * (Changed list) and `WorkspaceFile` (All tree) satisfy it, so the two views
 * order files identically for a given sort.
 */
export interface SortableFile {
  name: string;
  path: string;
  bytes: number | null;
  modified_at: number | null;
}

export function compareChangedFiles(sort: ChangedSort) {
  return (a: SortableFile, b: SortableFile): number => {
    if (sort === "recent") {
      const am = a.modified_at;
      const bm = b.modified_at;
      if (am === null && bm === null) return a.path.localeCompare(b.path);
      if (am === null) return 1;
      if (bm === null) return -1;
      if (am !== bm) return bm - am;
      return a.path.localeCompare(b.path);
    }
    if (sort === "size") {
      const ab = a.bytes;
      const bb = b.bytes;
      if (ab === null && bb === null) return a.path.localeCompare(b.path);
      if (ab === null) return 1;
      if (bb === null) return -1;
      if (ab !== bb) return bb - ab;
      return a.path.localeCompare(b.path);
    }
    if (sort === "type") {
      const ae = fileExtension(a.name);
      const be = fileExtension(b.name);
      if (ae !== be) return ae.localeCompare(be);
      return a.path.localeCompare(b.path);
    }
    return a.path.localeCompare(b.path);
  };
}

export function groupChangedFiles(files: WorkspaceChangedFile[], sort: ChangedSort) {
  const groups = new Map<string, WorkspaceChangedFile[]>();
  for (const file of files) {
    const root = file.repository_root ?? "";
    const group = groups.get(root) ?? [];
    group.push(file);
    groups.set(root, group);
  }
  return [...groups]
    .sort(([left], [right]) => (left === "" ? 1 : right === "" ? -1 : left.localeCompare(right)))
    .map(([root, groupFiles]) => ({ root, files: groupFiles.sort(compareChangedFiles(sort)) }));
}

function normalizeSearchQuery(query: string): string {
  return query.trim().toLowerCase();
}

const STAGE_FILTERS: { value: ChangedStageFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "staged", label: "Staged" },
  { value: "unstaged", label: "Unstaged" },
];

function stageChangeLabel(filter: ChangedStageFilter): string {
  if (filter === "staged") return "staged changes";
  if (filter === "unstaged") return "unstaged changes";
  return "changes";
}

function stageFileLabel(filter: ChangedStageFilter): string {
  if (filter === "staged") return "staged files";
  if (filter === "unstaged") return "unstaged files";
  return "changed files";
}

function ChangedStageFilterControl({
  value,
  onChange,
}: {
  value: ChangedStageFilter;
  onChange: (next: ChangedStageFilter) => void;
}) {
  const pill =
    "flex cursor-pointer items-center rounded-full px-2.5 py-[2px] text-[12px] font-medium leading-5 transition-colors";
  const activePill =
    "bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] text-foreground";
  const idlePill = "text-muted-foreground hover:text-foreground";
  return (
    <div
      role="radiogroup"
      aria-label="Change stage"
      className="mb-1 flex items-center gap-1 px-0.5"
    >
      {STAGE_FILTERS.map((option) => (
        <button
          key={option.value}
          type="button"
          role="radio"
          aria-checked={value === option.value}
          aria-label={option.label}
          onClick={() => onChange(option.value)}
          className={cn(pill, value === option.value ? activePill : idlePill)}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}

function supportsStageFiltering(files: WorkspaceChangedFile[]): boolean {
  return files.some(
    (file) => typeof file.staged === "boolean" || typeof file.unstaged === "boolean",
  );
}

function matchesStageFilter(file: WorkspaceChangedFile, filter: ChangedStageFilter): boolean {
  if (filter === "staged") return file.staged === true;
  if (filter === "unstaged") return file.unstaged === true;
  return true;
}

// Space between rows, in px (Tailwind `gap-0.5`).
const ROW_GAP_PX = 2;

const FileListItem = memo(FileListItemImpl, (prev, next) => {
  // `placement` is rebuilt on every list render; compare what the row draws from it.
  return (
    prev.file === next.file &&
    prev.isDeleted === next.isDeleted &&
    prev.onFileSelect === next.onFileSelect &&
    prev.conversationId === next.conversationId &&
    prev.showModifiedAt === next.showModifiedAt &&
    prev.placement.index === next.placement.index &&
    prev.placement.top === next.placement.top &&
    prev.placement.measureRef === next.placement.measureRef
  );
});

function FileListItemImpl({
  file,
  placement,
  isDeleted,
  onFileSelect,
  conversationId,
  showModifiedAt,
}: {
  file: WorkspaceChangedFile;
  placement: VirtualRowPlacement;
  isDeleted: boolean;
  onFileSelect: (path: string) => void;
  conversationId: string | undefined;
  showModifiedAt: boolean;
}) {
  const reveal = useRevealMenu(isDeleted ? null : file.path);
  const displayPath =
    file.repository_root && file.path.startsWith(`${file.repository_root}/`)
      ? file.path.slice(file.repository_root.length + 1)
      : file.path;
  const slash = displayPath.lastIndexOf("/");
  const dir = slash > 0 ? displayPath.slice(0, slash) : "";
  const hasDownload = !isDeleted && Boolean(conversationId);

  return (
    <li
      ref={placement.measureRef}
      data-index={placement.index}
      style={virtualRowStyle(placement.top)}
    >
      <div
        onContextMenu={reveal.onContextMenu}
        className={cn(
          "group flex w-full min-w-0 items-center gap-2 rounded-md py-0.5 pr-1 pl-2",
          isDeleted ? "opacity-50" : "hover:bg-muted",
        )}
      >
        <FileRowTooltip
          path={file.path}
          status={file.status}
          linesAdded={file.lines_added}
          linesRemoved={file.lines_removed}
          modifiedAt={file.modified_at}
          bytes={file.bytes}
        >
          <button
            type="button"
            className="flex min-w-0 flex-1 cursor-pointer items-baseline gap-1.5 text-left"
            onClick={() => onFileSelect(file.path)}
            aria-label={file.path}
          >
            <WorkspaceFileIcon path={file.path} className="self-center" />
            <span className={cn("truncate text-ui", isDeleted && "line-through")}>{file.name}</span>
            {dir && <span className="truncate text-muted-foreground text-sm">{dir}</span>}
          </button>
        </FileRowTooltip>
        {/* Fixed-width and always rendered: a variable diffstat ("+7 −1" vs
            "+1204 −318") would otherwise shift the copy button and status
            letter to a different x on every row. */}
        <span className={cn("flex shrink-0 items-center justify-end", ROW_META_SLOT_CLASS)}>
          {((file.lines_added ?? 0) !== 0 || (file.lines_removed ?? 0) !== 0) && (
            <span
              className="font-mono text-[10px]"
              aria-label={[
                file.lines_added !== null && `${file.lines_added} lines added`,
                file.lines_removed !== null && `${file.lines_removed} removed`,
              ]
                .filter(Boolean)
                .join(", ")}
            >
              {file.lines_added !== null && (
                <span className="text-green-600 dark:text-green-400">+{file.lines_added}</span>
              )}
              {file.lines_added !== null && file.lines_removed !== null && " "}
              {file.lines_removed !== null && (
                <span className="text-destructive">&minus;{file.lines_removed}</span>
              )}
            </span>
          )}
        </span>
        <span className={cn("flex shrink-0 items-center justify-center", ROW_STATUS_SLOT_CLASS)}>
          <span
            className={cn(
              "rounded px-1 py-0.5 font-mono text-[10px]",
              isDeleted
                ? "bg-destructive/10 text-destructive"
                : file.status === "created"
                  ? "bg-green-500/10 text-green-600 dark:text-green-400"
                  : "bg-amber-500/10 text-amber-600 dark:text-amber-400",
            )}
            title={gitStatusLabel(file.status)}
          >
            {gitStatusLetter(file.status)}
          </span>
        </span>
        {/* File size at rest, replaced by copy/download actions on hover — the
            same far-right slot used by the Files tree. */}
        <span
          className={cn("relative flex shrink-0 items-center justify-end", ROW_META_SLOT_CLASS)}
        >
          {showModifiedAt && file.modified_at !== null ? (
            <FileEditedTime modifiedAt={file.modified_at} />
          ) : file.bytes !== null && !isDeleted ? (
            <span className="text-muted-foreground text-sm group-hover:invisible">
              {formatBytes(file.bytes)}
            </span>
          ) : null}
          <span className="absolute inset-0 flex items-center justify-end gap-1">
            {hasDownload && conversationId ? (
              <FileDownloadButton conversationId={conversationId} path={file.path} />
            ) : (
              <span className={cn("shrink-0", ROW_ACTION_SIZE_CLASS)} aria-hidden />
            )}
            <CopyPathButton path={file.path} revealOnHover />
          </span>
        </span>
        {reveal.menu}
      </div>
    </li>
  );
}

function RepositoryFileGroup({
  root,
  children,
  count,
}: {
  root: string;
  children: ReactNode;
  count: number;
}) {
  const [collapsed, setCollapsed] = useState(false);
  const name = root || "Other files";
  const Chevron = collapsed ? ChevronRight : ChevronDown;
  return (
    <li>
      <div role="group" aria-label={name}>
        <button
          type="button"
          className="flex w-full items-center gap-1.5 rounded-md px-2 py-1 text-left text-ui hover:bg-muted"
          aria-expanded={!collapsed}
          aria-label={`${name}, ${count} changed files`}
          onClick={() => setCollapsed(!collapsed)}
        >
          <Chevron className="size-3.5 shrink-0" />
          {root && <GitBranch className="size-3.5 shrink-0 text-muted-foreground" />}
          <span className="min-w-0 flex-1 truncate">{name}</span>
          <span className="text-muted-foreground text-sm">{count}</span>
        </button>
        {!collapsed && children}
      </div>
    </li>
  );
}

/** One group's rows, windowed against the panel's scroller so only rows near the viewport mount. */
function ChangedFileRows({
  files,
  scrollElementRef,
  onFileSelect,
  conversationId,
  showModifiedAt,
}: {
  files: WorkspaceChangedFile[];
  scrollElementRef: RefObject<HTMLElement | null>;
  onFileSelect: (path: string) => void;
  conversationId: string | undefined;
  showModifiedAt: boolean;
}) {
  const rows = useMemo(() => files.map((file) => ({ id: file.path, file })), [files]);
  return (
    <VirtualSessionRows
      items={rows}
      scrollElementRef={scrollElementRef}
      revealId={null}
      gap={ROW_GAP_PX}
      renderRow={({ file }, placement) => (
        <FileListItem
          key={file.path}
          file={file}
          placement={placement}
          isDeleted={file.status === "deleted"}
          onFileSelect={onFileSelect}
          conversationId={conversationId}
          showModifiedAt={showModifiedAt}
        />
      )}
    />
  );
}

export function FlatFileList({
  files,
  isLoading,
  isError,
  error,
  onFileSelect,
  showHidden,
  onShowHidden,
  searchQuery,
  sort,
  conversationId,
  runnerWentOffline = false,
  scrollParentRef,
}: {
  files: WorkspaceChangedFile[] | undefined;
  isLoading: boolean;
  isError: boolean;
  error: Error | null;
  onFileSelect: (path: string) => void;
  showHidden: boolean;
  onShowHidden: () => void;
  searchQuery: string;
  sort: ChangedSort;
  /** Session ID used to fetch file content for downloads. */
  conversationId: string | undefined;
  /**
   * The runner went offline after being connected (session status
   * "failed", e.g. host restarted) — show the reconnect hint. When the
   * session simply hasn't started yet (a new session also 503s) this is
   * false and we fall through to the normal empty state instead.
   */
  runnerWentOffline?: boolean;
  /**
   * The scroll container the list lives in (FilesPanel's `<section>`), which
   * rows are windowed against. When omitted (tests, stories), the list
   * provides its own scroll container.
   */
  scrollParentRef?: RefObject<HTMLElement | null>;
}) {
  const [stageFilter, setStageFilter] = useState<ChangedStageFilter>("all");
  const ownScrollRef = useRef<HTMLDivElement>(null);
  const scrollElementRef = scrollParentRef ?? ownScrollRef;
  const normalizedSearchQuery = normalizeSearchQuery(searchQuery);
  const canFilterByStage = useMemo(() => supportsStageFiltering(files ?? []), [files]);
  const stageFilteredFiles = useMemo(() => {
    const allFiles = files ?? [];
    return canFilterByStage
      ? allFiles.filter((file) => matchesStageFilter(file, stageFilter))
      : allFiles;
  }, [files, canFilterByStage, stageFilter]);
  // Memoized so a re-render with unchanged files (a refetch, a store tick)
  // doesn't refilter and re-sort a list that can hold thousands of rows.
  const visibleFiles = useMemo(
    () =>
      stageFilteredFiles.filter(
        (f) => showHidden || !f.path.split("/").some((seg) => seg.startsWith(".")),
      ),
    [stageFilteredFiles, showHidden],
  );
  const sortedGroups = useMemo(() => groupChangedFiles(visibleFiles, sort), [visibleFiles, sort]);
  // Filtering keeps the sorted order, so typing a search never re-sorts.
  const groups = useMemo(
    () =>
      normalizedSearchQuery.length === 0
        ? sortedGroups
        : sortedGroups
            .map(({ root, files: groupFiles }) => ({
              root,
              files: groupFiles.filter(
                (f) =>
                  f.name.toLowerCase().includes(normalizedSearchQuery) ||
                  f.path.toLowerCase().includes(normalizedSearchQuery),
              ),
            }))
            .filter((group) => group.files.length > 0),
    [sortedGroups, normalizedSearchQuery],
  );
  if (isLoading) {
    return <p className="px-2 py-1 text-muted-foreground text-sm">Loading…</p>;
  }
  if (isError) {
    // Runner not connected. If it went offline after being up (host
    // restarted), guide the user to send a message to reconnect. If the
    // session just hasn't started, it isn't "asleep" — show the empty
    // state rather than alarm the user.
    if (error instanceof RunnerOfflineError) {
      if (runnerWentOffline) return <RunnerAsleepHint />;
      return <p className="px-2 py-1 text-muted-foreground text-sm">No workspace changes yet</p>;
    }
    return (
      <p className="px-2 py-1 text-destructive text-sm">
        Failed to load: {error instanceof Error ? error.message : String(error)}
      </p>
    );
  }
  if (!files || files.length === 0) {
    return <p className="px-2 py-1 text-muted-foreground text-sm">No workspace changes yet</p>;
  }
  const grouped = files.some((file) => file.repository_root);
  const hiddenCount = stageFilteredFiles.length - visibleFiles.length;
  const stageControl = canFilterByStage ? (
    <ChangedStageFilterControl value={stageFilter} onChange={setStageFilter} />
  ) : null;
  const stageChange = stageChangeLabel(stageFilter);
  const stageFiles = stageFileLabel(stageFilter);

  if (stageFilteredFiles.length === 0) {
    return (
      <>
        {stageControl}
        <p className="px-2 py-1 text-muted-foreground text-sm">No {stageChange}</p>
      </>
    );
  }
  if (visibleFiles.length === 0) {
    return (
      <>
        {stageControl}
        <p className="px-2 py-1 text-muted-foreground text-sm">
          All {stageChange} are in hidden files.{" "}
          <button
            type="button"
            className="cursor-pointer underline hover:text-foreground"
            onClick={onShowHidden}
          >
            Click to show
          </button>
        </p>
      </>
    );
  }
  if (groups.length === 0) {
    return (
      <>
        {stageControl}
        <p className="px-2 py-1 text-muted-foreground text-sm">
          No {stageFiles} match "{searchQuery.trim()}"
        </p>
      </>
    );
  }
  const list = (
    <>
      {stageControl}
      {hiddenCount > 0 && (
        <p className="px-2 py-1 text-muted-foreground text-sm">
          {hiddenCount} file{hiddenCount === 1 ? "" : "s"} hidden.{" "}
          <button
            type="button"
            className="cursor-pointer underline hover:text-foreground"
            onClick={onShowHidden}
          >
            Click to show
          </button>
        </p>
      )}
      <TooltipProvider>
        {grouped ? (
          <ul className="flex flex-col gap-0.5">
            {groups.map(({ root, files: groupFiles }) => (
              <RepositoryFileGroup
                key={`${conversationId}/${root}`}
                root={root}
                count={groupFiles.length}
              >
                <ChangedFileRows
                  files={groupFiles}
                  scrollElementRef={scrollElementRef}
                  onFileSelect={onFileSelect}
                  conversationId={conversationId}
                  showModifiedAt={sort === "recent"}
                />
              </RepositoryFileGroup>
            ))}
          </ul>
        ) : (
          <ChangedFileRows
            files={groups[0].files}
            scrollElementRef={scrollElementRef}
            onFileSelect={onFileSelect}
            conversationId={conversationId}
            showModifiedAt={sort === "recent"}
          />
        )}
      </TooltipProvider>
    </>
  );
  return scrollParentRef ? (
    list
  ) : (
    <div ref={ownScrollRef} className="h-full overflow-y-auto">
      {list}
    </div>
  );
}
