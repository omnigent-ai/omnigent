import {
  ExternalLinkIcon,
  LinkIcon,
  MoreHorizontalIcon,
  Trash2Icon,
  UploadIcon,
} from "lucide-react";
import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import {
  useMutation,
  useQueryClient,
  type UseInfiniteQueryResult,
  type InfiniteData,
  type QueryClient,
} from "@tanstack/react-query";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useWorkspaceDraftOwner } from "@/lib/workspaceDraftOwner";
import { saveProjectFileDraft } from "./projectFileDrafts";
import { Button } from "@/components/ui/button";
import { type AutoLoadBudget, useLoadMoreWhenVisible } from "@/components/InfiniteScrollSentinel";
import { factoryFileAccept } from "@/lib/attachments";
import { WorkspaceFileIcon } from "@/shell/WorkspaceFileIcon";
import { formatBytes } from "@/shell/fileStatusUtils";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import {
  deleteProjectFile,
  factoryKeys,
  uploadProjectFile,
  writeErrorMessage,
  type Page,
  type ProjectFile,
} from "@/lib/factoryApi";
import { Link, useRebasePath, useSearchParams } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";
import { openProjectLinkViewer, projectLinkHref, projectLinkName } from "@/lib/projectLinkUrl";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";

export type ProjectFileAction = "view" | "details" | "edit" | "rename" | "move" | "delete";

export function ProjectLinkMenu({
  name,
  onAction,
}: {
  name: string;
  onAction: (action: ProjectFileAction) => void;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button size="icon-sm" variant="ghost" aria-label={`Actions for ${name}`}>
          <MoreHorizontalIcon className="size-4" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem onSelect={() => onAction("rename")}>Rename</DropdownMenuItem>
        <DropdownMenuItem onSelect={() => onAction("move")}>Move to</DropdownMenuItem>
        <DropdownMenuSeparator />
        <DropdownMenuItem variant="destructive" onSelect={() => onAction("delete")}>
          Delete
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

export function fileReadDenied(error: unknown): boolean {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}

/** Lists refresh independently of open file content and review comments. */
export function refreshProjectFileLists(client: QueryClient, projectId: string) {
  return Promise.all([
    client.invalidateQueries({ queryKey: factoryKeys.fileList(projectId) }),
    client.invalidateQueries({ queryKey: factoryKeys.folders(projectId) }),
  ]);
}

export function refreshProjectFileReferences(
  client: QueryClient,
  projectId: string,
  file: ProjectFile,
) {
  void refreshProjectFileLists(client, projectId);
  if (file.ticket_id)
    void client.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, file.ticket_id) });
}

export function FileError({ error }: { error: unknown }) {
  return (
    <p role="alert" className="text-sm text-destructive">
      {writeErrorMessage(error)}
    </p>
  );
}

/** Paging stays visible even when a filtered page contains no matching rows. */
export function FilePages<T>({
  query,
  label,
}: {
  query: UseInfiniteQueryResult<InfiniteData<Page<T>>>;
  label: string;
}) {
  return (
    <>
      {query.isPending && <p role="status">Loading {label}…</p>}
      {query.isError && (
        <>
          <FileError error={query.error} />
          <Button
            variant="outline"
            size="sm"
            onClick={() =>
              query.isFetchNextPageError ? void query.fetchNextPage() : void query.refetch()
            }
          >
            Retry {label}
          </Button>
        </>
      )}
      {query.hasNextPage && !query.isFetchNextPageError && (
        <Button
          variant="outline"
          size="sm"
          disabled={query.isFetchingNextPage}
          onClick={() => void query.fetchNextPage()}
        >
          Load more {label}
        </Button>
      )}
    </>
  );
}

function filePagingLabel(label: string, isError: boolean, hasNextPage: boolean) {
  if (isError) return `Retry ${label}`;
  if (!hasNextPage) return `All ${label} loaded`;
  return `Load more ${label}`;
}

/** Automatically loads one page per scroll toward the end of the file list. */
export function AutoFilePages<T>({
  query,
  label,
  scrollRoot,
  scopeKey,
  accessLost = false,
}: {
  query: UseInfiniteQueryResult<InfiniteData<Page<T>>>;
  label: string;
  scrollRoot: RefObject<HTMLElement | null>;
  scopeKey: string;
  accessLost?: boolean;
}) {
  const budget = useRef<AutoLoadBudget>({ scope: scopeKey, count: 0 });
  const [scrollEpoch, setScrollEpoch] = useState(0);
  const [controlFocused, setControlFocused] = useState(false);
  const paused = accessLost || query.isError;
  const { sentinelRef, load } = useLoadMoreWhenVisible<HTMLDivElement>({
    hasMore: query.hasNextPage,
    isFetching: query.isFetching,
    fetchMore: query.fetchNextPage,
    scrollRoot,
    budget,
    limit: 1,
    scopeKey: `${scopeKey}:${scrollEpoch}`,
    paused,
  });
  useEffect(() => {
    const root = scrollRoot.current;
    if (!root || !query.hasNextPage || paused) return;
    let previousScrollTop = root.scrollTop;
    const resumeAutomaticLoading = () => {
      const nextScrollTop = root.scrollTop;
      const movedTowardEnd = nextScrollTop > previousScrollTop;
      previousScrollTop = nextScrollTop;
      if (!movedTowardEnd || budget.current.count === 0) return;
      budget.current.count = 0;
      setScrollEpoch((value) => value + 1);
    };
    root.addEventListener("scroll", resumeAutomaticLoading, { passive: true });
    return () => root.removeEventListener("scroll", resumeAutomaticLoading);
  }, [budget, paused, query.hasNextPage, scrollRoot]);
  const actionAvailable =
    !query.isFetching && (query.isError || (!accessLost && query.hasNextPage));
  const visibleFallback =
    query.isError ||
    (!accessLost && query.hasNextPage && !query.isFetching && budget.current.count > 0);
  const showControl = controlFocused || query.isError || (!accessLost && query.hasNextPage);
  const activate = () => {
    if (!actionAvailable) return;
    if (query.isError && !query.isFetchNextPageError) {
      void query.refetch();
      return;
    }
    // A manual page must not be followed by another automatic page until the reader scrolls.
    budget.current.count = 1;
    load(false);
  };
  return (
    <>
      {query.isPending && <p role="status">Loading {label}…</p>}
      {query.isError && <FileError error={query.error} />}
      {query.isFetchingNextPage && <p role="status">Loading more {label}…</p>}
      {query.hasNextPage && !paused && (
        <div ref={sentinelRef} aria-hidden="true" className="h-px" />
      )}
      {showControl && (
        <button
          type="button"
          className={`${visibleFallback ? "underline underline-offset-2 " : "sr-only "}rounded-sm text-sm text-muted-foreground focus-visible:not-sr-only focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring`}
          aria-disabled={!actionAvailable}
          aria-busy={query.isFetching}
          onFocus={() => setControlFocused(true)}
          onBlur={() => setControlFocused(false)}
          onClick={activate}
        >
          {filePagingLabel(label, query.isError, query.hasNextPage)}
        </button>
      )}
    </>
  );
}

export function ProjectFileUpload({
  projectId,
  ticketId,
  folder = "",
  label = "Upload file",
}: {
  projectId: string;
  ticketId?: string;
  folder?: string;
  label?: string;
}) {
  const input = useRef<HTMLInputElement>(null);
  const client = useQueryClient();
  const upload = useMutation({
    mutationFn: ({ file, folder: destinationFolder }: { file: File; folder: string }) =>
      uploadProjectFile(projectId, file, destinationFolder, ticketId),
    onSuccess: () => {
      void refreshProjectFileLists(client, projectId);
      if (ticketId)
        void client.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, ticketId) });
    },
  });
  return (
    <div className="flex flex-col items-start gap-2">
      <Button
        size="sm"
        variant="outline"
        disabled={upload.isPending}
        onClick={() => input.current?.click()}
      >
        <UploadIcon className="size-4" />
        {upload.isPending ? "Uploading…" : label}
      </Button>
      <input
        ref={input}
        type="file"
        hidden
        accept={factoryFileAccept()}
        aria-label={ticketId ? "Upload attachment" : "Upload project file"}
        onChange={(event) => {
          const file = event.target.files?.[0];
          if (file) upload.mutate({ file, folder });
          event.target.value = "";
        }}
      />
      {upload.isError && <FileError error={upload.error} />}
    </div>
  );
}

interface DeleteFileProps {
  projectId: string;
  file: ProjectFile;
  onDeleted: (id: string) => void;
}

export function ProjectFileDelete({
  iconOnly = false,
  disabled,
  ...props
}: DeleteFileProps & { iconOnly?: boolean; disabled?: boolean }) {
  const [trigger, setTrigger] = useState<HTMLButtonElement | null>(null);
  const label = `Delete ${props.file.filename}`;
  return (
    <>
      <Button
        type="button"
        variant={iconOnly ? "ghost" : "destructive"}
        size={iconOnly ? "icon-sm" : "default"}
        title={iconOnly ? label : undefined}
        aria-label={iconOnly ? label : undefined}
        aria-haspopup="dialog"
        disabled={disabled}
        onClick={(event) => setTrigger(event.currentTarget)}
      >
        {iconOnly ? <Trash2Icon aria-hidden className="size-4" /> : "Delete file"}
      </Button>
      {trigger && (
        <DeleteFileDialog {...props} trigger={trigger} onClose={() => setTrigger(null)} />
      )}
    </>
  );
}

function DeleteFileDialog({
  projectId,
  file,
  onDeleted,
  trigger,
  onClose,
}: DeleteFileProps & { trigger: HTMLButtonElement; onClose: () => void }) {
  const client = useQueryClient();
  const owner = useWorkspaceDraftOwner();
  // Lock the dialog before Escape can race the mutation observer's next render.
  const [deleting, setDeleting] = useState(false);
  const mutation = useMutation({
    mutationKey: [...factoryKeys.file(projectId, file.id), "write"],
    mutationFn: () => deleteProjectFile(projectId, file.id),
    onError: () => setDeleting(false),
    onSuccess: () => {
      saveProjectFileDraft(projectId, file.id, null, owner);
      onClose();
      onDeleted(file.id);
      refreshProjectFileReferences(client, projectId, file);
    },
  });
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !deleting) onClose();
      }}
    >
      <DialogContent
        className="max-h-[85dvh] overflow-y-auto"
        showCloseButton={!deleting}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          trigger.focus();
        }}
      >
        <DialogHeader>
          <DialogTitle>Permanently delete this file?</DialogTitle>
          <DialogDescription className="[overflow-wrap:anywhere]">
            {file.filename} will be permanently deleted. This cannot be undone.
          </DialogDescription>
        </DialogHeader>
        {mutation.error && <FileError error={mutation.error} />}
        <Button disabled={deleting} onClick={onClose}>
          Cancel
        </Button>
        <Button
          variant="destructive"
          disabled={deleting}
          loading={deleting}
          aria-label="Delete permanently"
          onClick={() => {
            setDeleting(true);
            mutation.mutate();
          }}
        >
          Delete permanently
        </Button>
      </DialogContent>
    </Dialog>
  );
}

export function ProjectFileList({
  projectId,
  onDeleted,
  files,
  onOpen,
  canEdit = false,
}: {
  projectId: string;
  onDeleted: (id: string) => void;
  files: ProjectFile[];
  onOpen: (id: string, action?: ProjectFileAction) => void;
  canEdit?: boolean;
}) {
  return (
    <ul>
      {files.map((file) => (
        <ProjectFileRow key={file.id} file={file} onOpen={onOpen} canEdit={canEdit}>
          {canEdit && file.type !== "link" && (
            <ProjectFileDelete iconOnly projectId={projectId} file={file} onDeleted={onDeleted} />
          )}
        </ProjectFileRow>
      ))}
    </ul>
  );
}

export function ProjectFileRow({
  file,
  onOpen,
  children,
  showTicketLink = true,
  canEdit = false,
}: {
  file: ProjectFile;
  onOpen: (id: string, action?: ProjectFileAction) => void;
  children?: ReactNode;
  showTicketLink?: boolean;
  canEdit?: boolean;
}) {
  const [search] = useSearchParams();
  const rebasePath = useRebasePath();
  const ticketSearch = new URLSearchParams(search);
  if (file.ticket_id) ticketSearch.set("ticket", file.ticket_id);
  const isLink = file.type === "link";
  const name = isLink ? projectLinkName(file.link_url, file.title) : file.title || file.filename;
  const destination = isLink ? projectLinkHref(file.link_url) : null;
  return (
    <li data-file-list-row className="flex items-center gap-3 p-3">
      {destination ? (
        <div data-file-list-content className="flex min-w-0 flex-1 items-center gap-3">
          <LinkIcon
            data-file-list-icon
            aria-hidden
            className="size-4 shrink-0 text-muted-foreground"
          />
          <span data-file-list-link-label className="min-w-0 flex-1">
            <span data-file-list-link-title className="flex min-w-0 items-center gap-2">
              <button
                data-file-list-name
                type="button"
                title={name}
                className="min-w-0 truncate text-left text-sm font-medium hover:underline"
                onClick={() => onOpen(file.id, canEdit ? "edit" : "details")}
              >
                {name}
              </button>
              <a
                href={destination}
                onClick={(event) => openProjectLinkViewer(event, destination, rebasePath)}
                target="_blank"
                rel="noopener noreferrer"
                title={destination}
                aria-label={`Open link: ${name}`}
                className="inline-flex size-6 shrink-0 items-center justify-center rounded-sm text-muted-foreground hover:text-foreground"
              >
                <ExternalLinkIcon aria-hidden className="size-3" />
              </a>
            </span>
            <span data-file-list-metadata className="block truncate text-xs text-muted-foreground">
              Link · <SessionUpdatedLabel updatedAt={file.created_at} />
            </span>
          </span>
        </div>
      ) : (
        <button
          data-file-list-content
          type="button"
          title={name}
          className="flex min-w-0 flex-1 items-center gap-3 text-left hover:underline"
          onClick={() => onOpen(file.id, isLink ? "details" : "view")}
        >
          {isLink ? (
            <LinkIcon data-file-list-icon className="size-4 shrink-0 text-muted-foreground" />
          ) : (
            <WorkspaceFileIcon
              path={file.filename}
              mimeType={file.content_type}
              className="size-4 shrink-0"
            />
          )}
          <span data-file-list-name className="min-w-0 flex-1 break-words text-sm">
            {name}
          </span>
          <span data-file-list-metadata className="shrink-0 text-xs text-muted-foreground">
            {isLink ? "Link" : formatBytes(file.bytes)}
          </span>
          <span data-file-list-metadata className="hidden text-xs text-muted-foreground sm:inline">
            <SessionUpdatedLabel updatedAt={file.created_at} />
          </span>
        </button>
      )}
      {showTicketLink && file.ticket_id && (
        <Link to={`?${ticketSearch}`} className="text-xs underline">
          Ticket
        </Link>
      )}
      {isLink && canEdit && (
        <ProjectLinkMenu name={name} onAction={(action) => onOpen(file.id, action)} />
      )}
      {children}
    </li>
  );
}
