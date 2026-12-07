import { LinkIcon, UploadIcon } from "lucide-react";
import { useRef } from "react";
import {
  useMutation,
  useQueryClient,
  type UseInfiniteQueryResult,
  type InfiniteData,
  type QueryClient,
} from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { factoryFileAccept } from "@/lib/attachments";
import { WorkspaceFileIcon } from "@/shell/WorkspaceFileIcon";
import { formatBytes } from "@/shell/fileStatusUtils";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import {
  factoryKeys,
  uploadProjectFile,
  writeErrorMessage,
  type Page,
  type ProjectFile,
} from "@/lib/factoryApi";
import { Link, useSearchParams } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";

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

export function ProjectFileList({
  files,
  onOpen,
}: {
  files: ProjectFile[];
  onOpen: (id: string) => void;
}) {
  return (
    <ul className="divide-y rounded-lg border">
      {files.map((file) => (
        <ProjectFileRow key={file.id} file={file} onOpen={onOpen} />
      ))}
    </ul>
  );
}

export function ProjectFileRow({
  file,
  onOpen,
  showTicketLink = true,
}: {
  file: ProjectFile;
  onOpen: (id: string) => void;
  showTicketLink?: boolean;
}) {
  const [search] = useSearchParams();
  const ticketSearch = new URLSearchParams(search);
  if (file.ticket_id) ticketSearch.set("ticket", file.ticket_id);
  return (
    <li className="flex items-center gap-3 p-3">
      <button
        type="button"
        className="flex min-w-0 flex-1 items-center gap-3 text-left hover:underline"
        onClick={() => onOpen(file.id)}
      >
        {file.type === "link" ? (
          <LinkIcon className="size-4 shrink-0" />
        ) : (
          <WorkspaceFileIcon
            path={file.filename}
            mimeType={file.content_type}
            className="size-4 shrink-0"
          />
        )}
        <span className="min-w-0 flex-1 break-words text-sm">{file.title || file.filename}</span>
        <span className="shrink-0 text-xs text-muted-foreground">
          {file.type === "link" ? "Link" : formatBytes(file.bytes)}
        </span>
        <span className="hidden text-xs text-muted-foreground sm:inline">
          <SessionUpdatedLabel updatedAt={file.created_at} />
        </span>
      </button>
      {showTicketLink && file.ticket_id && (
        <Link to={`?${ticketSearch}`} className="text-xs underline">
          Ticket
        </Link>
      )}
    </li>
  );
}
