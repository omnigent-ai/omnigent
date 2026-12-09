import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  PROJECT_PANEL_ROW,
  PROJECT_PANEL_LIST,
  ProjectPanelToolbar,
  ProjectPanelMessage,
  ProjectPanelError,
  useProjectPanelCount,
} from "./ProjectPanelLayout";
import { useRef, useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ChevronDownIcon,
  ChevronRightIcon,
  ExternalLinkIcon,
  FolderIcon,
  FolderOpenIcon,
  FolderPlusIcon,
  HouseIcon,
  LinkIcon,
  MoreHorizontalIcon,
  TicketIcon,
  UploadIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { showToast } from "@/components/ui/toast";
import {
  createProjectFolder,
  deleteProjectFile,
  deleteProjectFolder,
  listProjectLibrary,
  openProjectFile,
  renameProjectFolder,
  saveProjectLink,
  updateProjectFile,
  uploadProjectFile,
  type ProjectFile,
} from "@/lib/projectTicketsApi";
import { Link, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { formatBytes } from "@/shell/fileStatusUtils";
import { WorkspaceFileIcon } from "@/shell/WorkspaceFileIcon";
import { externalUrl, linkLabel } from "./externalLinks";
import { FileUploadTime } from "./ProjectFiles";
import { isHtmlProjectFile, useProjectHomeSetting } from "./projectHomeFile";
import { PROJECT_FOLDER_PARAM, ticketPanelSearch } from "./projectHomeNavigation";

/** The project's Files, by folder; the ticket panel's add control shares this key. */
export function projectLibraryQueryKey(projectId: string | null) {
  return ["project-files", projectId, "library"] as const;
}

/** The folder a path sits in: `"design/research"` → `"design"`; the top level is `""`. */
export function parentFolder(path: string): string {
  const slash = path.lastIndexOf("/");
  return slash < 0 ? "" : path.slice(0, slash);
}

export function folderName(path: string): string {
  return path.slice(path.lastIndexOf("/") + 1);
}

/** The folders directly inside *folder*, by name. */
export function childFolders(folders: string[], folder: string): string[] {
  return folders
    .filter((path) => path && parentFolder(path) === folder)
    .sort((left, right) => left.localeCompare(right, undefined, { sensitivity: "base" }));
}

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/** Shared docs the team keeps with the project, in folders; ticket evidence stays on tickets. */
export function ProjectFilesView({
  projectId,
  projectName,
}: {
  projectId: string | null;
  projectName: string;
}) {
  const [search, setSearch] = useSearchParams();
  const queryClient = useQueryClient();
  const homeSetting = useProjectHomeSetting(projectId);
  const library = useQuery({
    queryKey: projectLibraryQueryKey(projectId),
    queryFn: () => listProjectLibrary(projectId!),
    enabled: projectId !== null,
  });
  const folders = library.data?.folders ?? [];
  const requested = search.get(PROJECT_FOLDER_PARAM) ?? "";
  // A folder that no longer exists (renamed, or a stale link) shows the top level.
  const folder = !requested || folders.includes(requested) ? requested : "";
  const files = (library.data?.files ?? []).filter((file) => (file.folder ?? "") === folder);
  const subfolders = childFolders(folders, folder);
  const upload = useRef<HTMLInputElement>(null);
  const [uploading, setUploading] = useState(false);
  const [foldersOpen, setFoldersOpen] = useState(false);
  const [dialog, setDialog] = useState<FilesDialog | null>(null);

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["project-files", projectId] });
  const openFolder = (path: string) => {
    const next = new URLSearchParams(search);
    if (path) next.set(PROJECT_FOLDER_PARAM, path);
    else next.delete(PROJECT_FOLDER_PARAM);
    setSearch(next);
  };
  const uploadFiles = async (chosen: FileList | null) => {
    if (!projectId || !chosen?.length) return;
    setUploading(true);
    try {
      // One at a time, so a clashing name in the folder gets the next free number.
      for (const file of Array.from(chosen)) {
        // oxlint-disable-next-line no-await-in-loop
        await uploadProjectFile(projectId, file, folder);
      }
    } catch (error) {
      showToast(errorText(error, "Couldn't upload the file"));
    } finally {
      setUploading(false);
      if (upload.current) upload.current.value = "";
      void refresh();
    }
  };

  useProjectPanelCount(
    library.data ? library.data.files.length + library.data.folders.length : undefined,
  );
  if (projectId === null) return null;
  return (
    <div data-testid="project-files-view" className="@container/files flex min-w-0 flex-col">
      <ProjectPanelToolbar label="File actions">
        <Button
          variant="outline"
          size="sm"
          loading={uploading}
          onClick={() => upload.current?.click()}
        >
          <UploadIcon />
          Upload
        </Button>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="outline" size="sm">
              New
              <ChevronDownIcon aria-hidden />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem onSelect={() => setDialog({ kind: "new-folder" })}>
              <FolderPlusIcon aria-hidden />
              Folder…
            </DropdownMenuItem>
            <DropdownMenuItem onSelect={() => setDialog({ kind: "new-link" })}>
              <LinkIcon aria-hidden />
              Link…
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
        <input
          ref={upload}
          type="file"
          multiple
          hidden
          data-testid="project-files-upload"
          onChange={(event) => void uploadFiles(event.target.files)}
        />
      </ProjectPanelToolbar>
      <div className="flex min-w-0 items-center gap-2 border-b border-border/60 px-4 py-2">
        <Popover open={foldersOpen} onOpenChange={setFoldersOpen}>
          <PopoverTrigger asChild>
            <Button variant="outline" size="sm" className="shrink-0 @min-[40rem]/files:hidden">
              <FolderIcon />
              Folders
              <ChevronDownIcon />
            </Button>
          </PopoverTrigger>
          <PopoverContent
            align="start"
            aria-label="Choose folder"
            className="max-h-80 w-64 overflow-y-auto p-2"
          >
            <FolderTree
              projectName={projectName}
              folders={folders}
              current={folder}
              onOpen={(path) => {
                openFolder(path);
                setFoldersOpen(false);
              }}
            />
          </PopoverContent>
        </Popover>
        <Breadcrumbs projectName={projectName} folder={folder} onOpen={openFolder} />
      </div>
      <div className="flex min-w-0 flex-1">
        <nav
          aria-label="Folders"
          className="hidden w-44 shrink-0 border-r border-border/60 p-2 @min-[40rem]/files:block"
        >
          <FolderTree
            projectName={projectName}
            folders={folders}
            current={folder}
            onOpen={openFolder}
          />
        </nav>
        <section aria-label="Files in this folder" className="flex min-w-0 flex-1 flex-col">
          {library.error && library.data && (
            <ProjectPanelError
              error={library.error}
              hasData
              onRetry={() => void library.refetch()}
            />
          )}
          {library.isLoading ? (
            <div className="flex justify-center p-6">
              <Spinner aria-label="Loading files" />
            </div>
          ) : library.error && !library.data ? (
            <ProjectPanelError
              error={library.error}
              hasData={library.data !== undefined}
              onRetry={() => void library.refetch()}
            />
          ) : subfolders.length === 0 && files.length === 0 ? (
            <ProjectPanelMessage>
              {folder
                ? "This folder is empty. Upload a file, add a link, or move one here."
                : "No files yet. Upload a design doc or plan, add a link to one kept elsewhere, or ask an agent to save one here. Screenshots and logs saved for a ticket stay on that ticket."}
            </ProjectPanelMessage>
          ) : (
            <ul className={PROJECT_PANEL_LIST}>
              {subfolders.map((path) => (
                <FolderRow
                  key={path}
                  path={path}
                  count={countInside(library.data!, path)}
                  onOpen={() => openFolder(path)}
                  onRename={() => setDialog({ kind: "rename-folder", path })}
                  onDelete={() => setDialog({ kind: "delete-folder", path })}
                />
              ))}
              {files.map((file) => (
                <FileRow
                  key={file.id}
                  file={file}
                  compact
                  isHome={file.id === homeSetting.homePageId}
                  onSetHome={
                    homeSetting.canChoose && isHtmlProjectFile(file)
                      ? (on) => homeSetting.setHomePage(on ? file.id : null)
                      : undefined
                  }
                  onRename={() => setDialog({ kind: "rename-file", file })}
                  onMove={() => setDialog({ kind: "move-file", file })}
                  onRemove={() => setDialog({ kind: "remove-file", file })}
                  onDelete={() => setDialog({ kind: "delete-file", file })}
                />
              ))}
            </ul>
          )}
        </section>
      </div>
      {dialog && (
        <FilesDialogs
          dialog={dialog}
          projectId={projectId}
          projectName={projectName}
          folder={folder}
          folders={folders}
          onDone={(openPath) => {
            setDialog(null);
            void refresh();
            if (openPath !== undefined) openFolder(openPath);
          }}
          onCancel={() => setDialog(null)}
        />
      )}
    </div>
  );
}

function countInside(library: { files: ProjectFile[]; folders: string[] }, path: string): number {
  const inside = (candidate: string) => candidate === path || candidate.startsWith(`${path}/`);
  return (
    library.files.filter((file) => inside(file.folder ?? "")).length +
    library.folders.filter((folder) => folder !== path && inside(folder)).length
  );
}

function FolderTree({
  projectName,
  folders,
  current,
  onOpen,
}: {
  projectName: string;
  folders: string[];
  current: string;
  onOpen: (path: string) => void;
}) {
  const item = (path: string, label: string, depth: number) => (
    <li key={path || "/"}>
      <button
        type="button"
        aria-current={path === current ? "page" : undefined}
        onClick={() => onOpen(path)}
        style={{ paddingLeft: `${0.5 + depth * 0.875}rem` }}
        className={cn(
          "flex w-full min-w-0 items-center gap-2 rounded-md py-1.5 pr-2 text-left text-sm transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
          path === current
            ? "bg-brand-accent/10 font-medium text-brand-accent"
            : "text-foreground hover:bg-muted",
        )}
      >
        {path === current ? (
          <FolderOpenIcon aria-hidden className="size-4 shrink-0" />
        ) : (
          <FolderIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
        )}
        <span className="truncate">{label}</span>
      </button>
    </li>
  );
  const branch = (folder: string, depth: number): ReactNode[] =>
    childFolders(folders, folder).flatMap((path) => [
      item(path, folderName(path), depth),
      ...branch(path, depth + 1),
    ]);
  return <ul className="space-y-0.5">{[item("", projectName, 0), ...branch("", 1)]}</ul>;
}

function Breadcrumbs({
  projectName,
  folder,
  onOpen,
}: {
  projectName: string;
  folder: string;
  onOpen: (path: string) => void;
}) {
  const parts = folder ? folder.split("/") : [];
  return (
    <nav aria-label="Folder path" className="flex min-w-0 items-center gap-1 text-sm">
      {[projectName, ...parts].map((label, index) => {
        const path = parts.slice(0, index).join("/");
        const last = index === parts.length;
        return (
          <span key={path || "/"} className="flex min-w-0 items-center gap-1">
            {index > 0 && (
              <ChevronRightIcon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
            )}
            {last ? (
              <span aria-current="page" className="truncate font-semibold">
                {label}
              </span>
            ) : (
              <button
                type="button"
                onClick={() => onOpen(path)}
                className="truncate text-muted-foreground hover:text-foreground hover:underline"
              >
                {label}
              </button>
            )}
          </span>
        );
      })}
    </nav>
  );
}

function RowMenu({ label, children }: { label: string; children: ReactNode }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="ghost" size="icon" className="size-8" aria-label={label}>
          <MoreHorizontalIcon />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">{children}</DropdownMenuContent>
    </DropdownMenu>
  );
}

function FolderRow({
  path,
  count,
  onOpen,
  onRename,
  onDelete,
}: {
  path: string;
  count: number;
  onOpen: () => void;
  onRename: () => void;
  onDelete: () => void;
}) {
  const name = folderName(path);
  return (
    <li className={PROJECT_PANEL_ROW} data-testid="project-folder-row">
      <button
        type="button"
        onClick={onOpen}
        className="flex min-w-0 flex-1 items-center gap-3 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <FolderIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium hover:underline">{name}</span>
          <span className="block text-xs text-muted-foreground tabular-nums">
            {count === 0 ? "Empty" : `${count} ${count === 1 ? "item" : "items"}`}
          </span>
        </span>
      </button>
      <RowMenu label={`Actions for folder ${name}`}>
        <DropdownMenuItem onSelect={onRename}>Rename or move…</DropdownMenuItem>
        <DropdownMenuItem variant="destructive" onSelect={onDelete}>
          Delete folder…
        </DropdownMenuItem>
      </RowMenu>
    </li>
  );
}

function FileRow({
  file,
  compact,
  isHome = false,
  onSetHome,
  onRename,
  onMove,
  onRemove,
  onDelete,
}: {
  file: ProjectFile;
  compact: boolean;
  /** The project opens on this file. */
  isHome?: boolean;
  /** Makes it, or stops it being, the Home page; absent when the viewer can't choose. */
  onSetHome?: (on: boolean) => void;
  onRename: () => void;
  onMove: () => void;
  onRemove: () => void;
  onDelete: () => void;
}) {
  const [search] = useSearchParams();
  const name = file.title || file.filename;
  const updated = file.updated_at ?? file.created_at;
  const link = file.kind === "link" ? externalUrl(file.link_url) : null;
  return (
    <li className={PROJECT_PANEL_ROW} data-testid="project-file-row">
      {link ? (
        <LinkRowTarget url={link} name={name} updated={updated} compact={compact} />
      ) : (
        <button
          type="button"
          title={name}
          onClick={() =>
            void openProjectFile(file.url, file.filename).catch((error: unknown) =>
              showToast(errorText(error, "Couldn't open the file")),
            )
          }
          className="flex min-w-0 flex-1 items-center gap-3 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <WorkspaceFileIcon path={file.filename} mimeType={file.content_type} className="size-4" />
          <span className="min-w-0 flex-1">
            <span className="flex min-w-0 items-center gap-2">
              <span className="truncate text-sm font-medium hover:underline">{name}</span>
              {isHome && (
                <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-muted px-1.5 py-0.5 text-[11px] font-medium text-muted-foreground">
                  <HouseIcon aria-hidden className="size-3" />
                  Home page
                </span>
              )}
            </span>
            {compact && (
              <span className="block text-xs text-muted-foreground">
                {formatBytes(file.bytes)} · <FileUploadTime createdAt={updated} />
              </span>
            )}
          </span>
          {!compact && (
            <>
              <span className="w-28 shrink-0 text-right text-xs text-muted-foreground">
                <FileUploadTime createdAt={updated} />
              </span>
              <span className="w-16 shrink-0 text-right text-xs text-muted-foreground tabular-nums">
                {formatBytes(file.bytes)}
              </span>
            </>
          )}
        </button>
      )}
      {/* A fixed slot keeps the time and size columns aligned whether or not it's linked. */}
      <span className="flex w-6 shrink-0 justify-center">
        {file.ticket_id && (
          <Link
            to={ticketPanelSearch(file.ticket_id, search)}
            aria-label="Open its ticket"
            title="Open its ticket"
            className="shrink-0 rounded-sm p-1 text-muted-foreground hover:text-foreground"
          >
            <TicketIcon aria-hidden className="size-3.5" />
          </Link>
        )}
      </span>
      <RowMenu label={`Actions for ${name}`}>
        <DropdownMenuItem onSelect={onRename}>Rename…</DropdownMenuItem>
        <DropdownMenuItem onSelect={onMove}>Move to…</DropdownMenuItem>
        {file.ticket_id && (
          <DropdownMenuItem onSelect={onRemove}>Keep on its ticket only</DropdownMenuItem>
        )}
        {onSetHome && (
          <DropdownMenuItem onSelect={() => onSetHome(!isHome)}>
            {isHome ? "Stop using as Home page" : "Use as Home page"}
          </DropdownMenuItem>
        )}
        <DropdownMenuSeparator />
        <DropdownMenuItem variant="destructive" onSelect={onDelete}>
          Delete…
        </DropdownMenuItem>
      </RowMenu>
    </li>
  );
}

/** A saved link's row: its name and kind, opening the address in a new tab. */
function LinkRowTarget({
  url,
  name,
  updated,
  compact,
}: {
  url: URL;
  name: string;
  updated: number;
  compact: boolean;
}) {
  const kind = linkLabel(url);
  return (
    <a
      href={url.href}
      target="_blank"
      rel="noopener noreferrer"
      title={url.href}
      className="flex min-w-0 flex-1 items-center gap-3 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <LinkIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
      <span className="min-w-0 flex-1">
        <span className="flex min-w-0 items-center gap-2">
          <span className="truncate text-sm font-medium hover:underline">{name}</span>
          {!compact && (
            <span className="max-w-60 shrink-0 truncate text-xs text-muted-foreground">{kind}</span>
          )}
          <ExternalLinkIcon aria-hidden className="size-3 shrink-0 text-muted-foreground" />
        </span>
        {compact && (
          <span className="block truncate text-xs text-muted-foreground">
            <span>{kind}</span> · <FileUploadTime createdAt={updated} />
          </span>
        )}
      </span>
      {!compact && (
        <>
          <span className="w-28 shrink-0 text-right text-xs text-muted-foreground">
            <FileUploadTime createdAt={updated} />
          </span>
          {/* Links have no size; the empty slot keeps the columns aligned with files. */}
          <span className="w-16 shrink-0" />
        </>
      )}
    </a>
  );
}

type FilesDialog =
  | { kind: "new-folder" }
  | { kind: "new-link" }
  | { kind: "rename-folder"; path: string }
  | { kind: "delete-folder"; path: string }
  | { kind: "rename-file"; file: ProjectFile }
  | { kind: "move-file"; file: ProjectFile }
  | { kind: "remove-file"; file: ProjectFile }
  | { kind: "delete-file"; file: ProjectFile };

function FilesDialogs({
  dialog,
  projectId,
  projectName,
  folder,
  folders,
  onDone,
  onCancel,
}: {
  dialog: FilesDialog;
  projectId: string;
  projectName: string;
  folder: string;
  folders: string[];
  /** After a change; a path opens that folder. */
  onDone: (openPath?: string) => void;
  onCancel: () => void;
}) {
  const queryClient = useQueryClient();
  // An open ticket panel reads each file under its URL; keep its "In Files" state current.
  const changed = (file: ProjectFile) => queryClient.setQueryData(["project-file", file.url], file);
  switch (dialog.kind) {
    case "new-folder":
      return (
        <NameDialog
          title="New folder"
          description={folder ? `Inside ${folderName(folder)}.` : `At the top of ${projectName}.`}
          confirm="Create"
          initial=""
          onCancel={onCancel}
          onSubmit={async (name) => {
            await createProjectFolder(projectId, folder ? `${folder}/${name}` : name);
            onDone();
          }}
        />
      );
    case "new-link":
      return (
        <LinkDialog
          description={
            folder ? `Saved in ${folderName(folder)}.` : `Saved at the top of ${projectName}.`
          }
          onCancel={onCancel}
          onSubmit={async (url, title) => {
            await saveProjectLink(projectId, { url, title: title || undefined, folder });
            onDone();
          }}
        />
      );
    case "rename-folder":
      return (
        <NameDialog
          title="Rename or move folder"
          description="Use a / to move it, for example archive/2026."
          confirm="Save"
          initial={dialog.path}
          onCancel={onCancel}
          onSubmit={async (name) => {
            const path = await renameProjectFolder(projectId, dialog.path, name);
            onDone(
              folder === dialog.path || folder.startsWith(`${dialog.path}/`) ? path : undefined,
            );
          }}
        />
      );
    case "delete-folder":
      return (
        <ConfirmDialog
          title={`Delete ${folderName(dialog.path)}?`}
          description="Only an empty folder can be deleted. Move or delete its files first."
          confirm="Delete folder"
          onCancel={onCancel}
          onConfirm={async () => {
            await deleteProjectFolder(projectId, dialog.path);
            onDone(folder === dialog.path ? parentFolder(dialog.path) : undefined);
          }}
        />
      );
    case "rename-file":
      return (
        <NameDialog
          title={dialog.file.kind === "link" ? "Rename link" : "Rename file"}
          confirm="Save"
          initial={dialog.file.title || dialog.file.filename}
          onCancel={onCancel}
          onSubmit={async (name) => {
            await updateProjectFile(projectId, dialog.file.id, { title: name });
            onDone();
          }}
        />
      );
    case "move-file":
      return (
        <FolderPickerDialog
          title={`Move ${dialog.file.title || dialog.file.filename}`}
          confirm="Move here"
          projectName={projectName}
          folders={folders}
          initial={dialog.file.folder ?? ""}
          onCancel={onCancel}
          onPick={async (path) => {
            changed(await updateProjectFile(projectId, dialog.file.id, { folder: path }));
            onDone();
          }}
        />
      );
    case "remove-file":
      return (
        <ConfirmDialog
          title="Keep it on its ticket only?"
          description="It leaves the project's Files but stays on the ticket it was saved for."
          confirm="Keep on ticket only"
          onCancel={onCancel}
          onConfirm={async () => {
            changed(await updateProjectFile(projectId, dialog.file.id, { in_project: false }));
            onDone();
          }}
        />
      );
    case "delete-file":
      return (
        <ConfirmDialog
          title={`Delete ${dialog.file.title || dialog.file.filename}?`}
          description="It's removed from the project and from any ticket that links it. This can't be undone."
          confirm="Delete"
          onCancel={onCancel}
          onConfirm={async () => {
            await deleteProjectFile(projectId, dialog.file.id);
            onDone();
          }}
        />
      );
  }
}

function useSubmit(action: () => Promise<void>, fallback: string) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (reason) {
      setError(errorText(reason, fallback));
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, run };
}

function NameDialog({
  title,
  description,
  confirm,
  initial,
  onSubmit,
  onCancel,
}: {
  title: string;
  description?: string;
  confirm: string;
  initial: string;
  onSubmit: (name: string) => Promise<void>;
  onCancel: () => void;
}) {
  const [name, setName] = useState(initial);
  const { busy, error, run } = useSubmit(() => onSubmit(name.trim()), "Couldn't save that");
  return (
    <Dialog open onOpenChange={(open) => !open && onCancel()}>
      <DialogContent className="sm:max-w-md">
        <form
          className="contents"
          onSubmit={(event) => {
            event.preventDefault();
            if (name.trim()) void run();
          }}
        >
          <DialogHeader>
            <DialogTitle>{title}</DialogTitle>
            {description ? (
              <DialogDescription>{description}</DialogDescription>
            ) : (
              <DialogDescription className="sr-only">{title}</DialogDescription>
            )}
          </DialogHeader>
          <Input
            autoFocus
            aria-label="Name"
            value={name}
            maxLength={200}
            onChange={(event) => setName(event.target.value)}
          />
          {error && (
            <p role="alert" className="text-sm text-destructive">
              {error}
            </p>
          )}
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={onCancel}>
              Cancel
            </Button>
            <Button type="submit" loading={busy} disabled={!name.trim()}>
              {confirm}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/** Add a link to something kept elsewhere, such as a shared doc, with an optional name. */
export function LinkDialog({
  description,
  onSubmit,
  onCancel,
}: {
  description: string;
  onSubmit: (url: string, title: string) => Promise<void>;
  onCancel: () => void;
}) {
  const [address, setAddress] = useState("");
  const [name, setName] = useState("");
  const valid = externalUrl(address.trim()) !== null;
  const { busy, error, run } = useSubmit(
    () => onSubmit(address.trim(), name.trim()),
    "Couldn't add that link",
  );
  return (
    <Dialog open onOpenChange={(open) => !open && onCancel()}>
      <DialogContent className="sm:max-w-md">
        <form
          className="contents"
          onSubmit={(event) => {
            event.preventDefault();
            if (valid) void run();
          }}
        >
          <DialogHeader>
            <DialogTitle>Add a link</DialogTitle>
            <DialogDescription>{description}</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <Input
              autoFocus
              aria-label="Link"
              type="url"
              inputMode="url"
              autoComplete="off"
              spellCheck={false}
              placeholder="https://…"
              value={address}
              maxLength={2048}
              onChange={(event) => setAddress(event.target.value)}
            />
            <Input
              aria-label="Name"
              placeholder="Name (optional)"
              value={name}
              maxLength={200}
              onChange={(event) => setName(event.target.value)}
            />
          </div>
          {error && (
            <p role="alert" className="text-sm text-destructive">
              {error}
            </p>
          )}
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={onCancel}>
              Cancel
            </Button>
            <Button type="submit" loading={busy} disabled={!valid}>
              Add link
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function ConfirmDialog({
  title,
  description,
  confirm,
  onConfirm,
  onCancel,
}: {
  title: string;
  description: string;
  confirm: string;
  onConfirm: () => Promise<void>;
  onCancel: () => void;
}) {
  const { busy, error, run } = useSubmit(onConfirm, "Couldn't do that");
  return (
    <Dialog open onOpenChange={(open) => !open && onCancel()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <DialogFooter>
          <Button variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
          <Button variant="destructive" loading={busy} onClick={() => void run()}>
            {confirm}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** Pick a folder of the project's Files; used to move a file and to add a ticket's file. */
export function FolderPickerDialog({
  title,
  description,
  confirm,
  projectName,
  folders,
  initial,
  onPick,
  onCancel,
}: {
  title: string;
  description?: string;
  confirm: string;
  /** Names the top level; "Top level" when the project's name isn't at hand. */
  projectName?: string;
  folders: string[];
  initial: string;
  onPick: (path: string) => Promise<void>;
  onCancel: () => void;
}) {
  const [picked, setPicked] = useState(initial);
  const { busy, error, run } = useSubmit(() => onPick(picked), "Couldn't move it");
  const options = ["", ...[...folders].sort((left, right) => left.localeCompare(right))];
  return (
    <Dialog open onOpenChange={(open) => !open && onCancel()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description ?? "Pick a folder."}</DialogDescription>
        </DialogHeader>
        <ul
          role="radiogroup"
          aria-label="Folders"
          className="max-h-72 space-y-0.5 overflow-y-auto rounded-md border border-border/60 p-1"
        >
          {options.map((path) => {
            const depth = path ? path.split("/").length : 0;
            return (
              <li key={path || "/"}>
                <button
                  type="button"
                  role="radio"
                  aria-checked={picked === path}
                  onClick={() => setPicked(path)}
                  style={{ paddingLeft: `${0.5 + depth * 0.875}rem` }}
                  className={cn(
                    "flex w-full items-center gap-2 rounded py-1.5 pr-2 text-left text-sm",
                    picked === path ? "bg-brand-accent/10 text-brand-accent" : "hover:bg-muted",
                  )}
                >
                  <FolderIcon aria-hidden className="size-4 shrink-0" />
                  <span className="truncate">
                    {path ? folderName(path) : (projectName ?? "Top level")}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <DialogFooter>
          <Button variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
          <Button loading={busy} onClick={() => void run()}>
            {confirm}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** On a ticket's file: "Add to Files" files it in a folder; once added, links to its folder. */
export function TicketFileFilesControl({
  projectId,
  file,
  onChanged,
}: {
  projectId: string;
  file: ProjectFile;
  onChanged: (file: ProjectFile) => void;
}) {
  const queryClient = useQueryClient();
  const [picking, setPicking] = useState(false);
  const library = useQuery({
    queryKey: projectLibraryQueryKey(projectId),
    queryFn: () => listProjectLibrary(projectId),
    enabled: picking,
  });
  if (file.in_project === undefined) return null;
  if (file.in_project) {
    const search = new URLSearchParams({
      tab: "files",
      ...(file.folder ? { folder: file.folder } : {}),
    });
    return (
      <Link
        to={`?${search}`}
        title={file.folder ? `In Files: ${file.folder}` : "In the project's Files"}
        className="shrink-0 rounded-sm px-2 text-xs text-muted-foreground hover:text-foreground hover:underline"
      >
        In Files
      </Link>
    );
  }
  return (
    <>
      <Button
        variant="ghost"
        size="sm"
        className="shrink-0 text-xs text-muted-foreground"
        onClick={() => setPicking(true)}
      >
        Add to Files
      </Button>
      {picking && (
        <FolderPickerDialog
          title={`Add ${file.title || file.filename} to Files`}
          description="It stays on this ticket too. Pick a folder in the project's Files."
          confirm="Add to Files"
          folders={library.data?.folders ?? []}
          initial=""
          onCancel={() => setPicking(false)}
          onPick={async (path) => {
            const updated = await updateProjectFile(projectId, file.id, { folder: path });
            setPicking(false);
            onChanged(updated);
            void queryClient.invalidateQueries({ queryKey: ["project-files", projectId] });
          }}
        />
      )}
    </>
  );
}
