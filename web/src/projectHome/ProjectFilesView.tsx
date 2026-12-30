import { useEffect, useRef, useState } from "react";
import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { FolderIcon, XIcon } from "lucide-react";
import { FILE_TREE_THEME } from "@/components/file-tree/fileTreeStyle";
import { useResolvedThemeMode } from "@/components/theme/useResolvedThemeMode";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  createProjectFolder,
  factoryFilesUnsupported,
  deleteProjectFolder,
  factoryKeys,
  listProjectFiles,
  listProjectFolders,
} from "@/lib/factoryApi";
import { Link, useSearchParams, useReplaceSearchParams } from "@/lib/routing";
import { getSessionSharePath } from "@/lib/shareLink";
import { useFactoryLead } from "./useFactoryLead";
import { PROJECT_TOOL_PARAM } from "./projectHomeNavigation";
import {
  AutoFilePages,
  FileError,
  FilePages,
  ProjectFileList,
  ProjectFileUpload,
  fileReadDenied,
  refreshProjectFileLists,
  type ProjectFileAction,
} from "./ProjectFiles";
import { ProjectLinkCreate } from "./ProjectLinks";
import { notifyProjectFileDeleted, ProjectFileViewer } from "./ProjectFileViewer";

/** Include implied parents of file paths and registered empty folders. */
export function projectFolderPaths(paths: string[]): string[] {
  const folders = new Set<string>();
  for (const path of paths) {
    const parts = path.split("/").filter(Boolean);
    for (let count = 1; count <= parts.length; count++)
      folders.add(parts.slice(0, count).join("/"));
  }
  return [...folders].sort((left, right) => left.localeCompare(right));
}

/** Project documents, organized by folder. Mounted only inside the Factory gate. */
export function ProjectFilesView({
  projectId,
  projectName,
  canEdit,
  level,
  onClose,
}: {
  projectId: string;
  projectName: string;
  canEdit: boolean;
  level: number;
  onClose?: () => void;
}) {
  const colorScheme = useResolvedThemeMode();
  const { lead } = useFactoryLead(projectId, false);
  // The roster lists the session only when this viewer can read it.
  const leadSessionId = lead?.active_session?.id ?? null;
  const [search] = useSearchParams();
  const replaceSearch = useReplaceSearchParams();
  const currentSearch = useRef(search);
  currentSearch.current = search;
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const folder = search.get("folder") ?? "";
  const [fileDialog, setFileDialog] = useState<{ id: string; action: ProjectFileAction } | null>(
    null,
  );
  const openFile = (id: string, action: ProjectFileAction = "view") =>
    setFileDialog({ id, action });
  const onDeleted = (deletedId: string) =>
    setFileDialog((current) => (current?.id === deletedId ? null : current));
  const [newFolder, setNewFolder] = useState("");
  const [creatingFolder, setCreatingFolder] = useState(false);
  const newFolderInput = useRef<HTMLInputElement>(null);
  const newMenuTrigger = useRef<HTMLButtonElement>(null);
  const closeFolderForm = () => {
    setCreatingFolder(false);
    newMenuTrigger.current?.focus();
  };
  const heading = useRef<HTMLHeadingElement>(null);
  const panel = onClose !== undefined;
  const scrollRoot = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (panel) heading.current?.focus();
  }, [panel]);
  const client = useQueryClient();
  const files = useInfiniteQuery({
    queryKey: factoryKeys.fileList(projectId),
    queryFn: ({ pageParam }) => listProjectFiles(projectId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    retry: false,
  });
  const folders = useInfiniteQuery({
    queryKey: factoryKeys.folders(projectId),
    queryFn: ({ pageParam }) => listProjectFolders(projectId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    retry: false,
  });
  const accessLost = fileReadDenied(files.error) || fileReadDenied(folders.error);
  const entries = accessLost ? [] : (files.data?.pages.flatMap((page) => page.data) ?? []);
  const registered = accessLost
    ? []
    : (folders.data?.pages.flatMap((page) => page.data.map((entry) => entry.path)) ?? []);
  const paths = projectFolderPaths([...registered, ...entries.map((entry) => entry.folder)]);
  const children = paths.filter(
    (path) => path.slice(0, Math.max(0, path.lastIndexOf("/"))) === folder,
  );
  const visible = entries.filter((entry) => (entry.folder ?? "") === folder);
  const refresh = () => refreshProjectFileLists(client, projectId);
  const changeFolder = (path: string, from = search) => {
    const next = new URLSearchParams(from);
    if (path) next.set("folder", path);
    else next.delete("folder");
    replaceSearch(next);
  };
  const create = useMutation({
    mutationFn: ({ path }: { name: string; path: string }) => createProjectFolder(projectId, path),
    onSuccess: (_result, { name }) => {
      setNewFolder((current) => (current === name ? "" : current));
      void refresh();
    },
  });
  const remove = useMutation({
    mutationFn: (path: string) => deleteProjectFolder(projectId, path),
    onSuccess: (_result, path) => {
      const latest = currentSearch.current;
      if (
        mounted.current &&
        (!panel || latest.get(PROJECT_TOOL_PARAM) === "files") &&
        (latest.get("folder") ?? "") === path
      ) {
        changeFolder(path.slice(0, Math.max(0, path.lastIndexOf("/"))), latest);
      }
      void refresh();
    },
  });
  const unsupported =
    factoryFilesUnsupported(files.error) || factoryFilesUnsupported(folders.error);
  const writable = canEdit && !accessLost && !unsupported;
  return (
    <section aria-label="Project files" className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex min-h-16 shrink-0 flex-wrap items-center gap-2 border-b px-4 py-3">
        <h2 ref={heading} tabIndex={-1} className="mr-auto text-base font-medium outline-none">
          Files{" "}
          {!accessLost && !unsupported && files.data && (
            <>
              <span aria-hidden="true" className="text-sm font-normal text-muted-foreground">
                ({entries.length}
                {files.hasNextPage ? "+" : ""})
              </span>
              <span className="sr-only">
                {" "}
                {entries.length}
                {files.hasNextPage ? " or more" : ""} files loaded
              </span>
            </>
          )}
        </h2>
        {writable && (
          <>
            <ProjectFileUpload projectId={projectId} folder={folder} label="Upload" />
            <ProjectLinkCreate
              projectId={projectId}
              projectName={projectName}
              folder={folder}
              triggerRef={newMenuTrigger}
              onCreateFolder={() => {
                setCreatingFolder(true);
                requestAnimationFrame(() => newFolderInput.current?.focus());
              }}
            />
          </>
        )}
        {onClose && (
          <Button size="icon-sm" variant="ghost" aria-label="Close files" onClick={onClose}>
            <XIcon className="size-4" />
          </Button>
        )}
      </header>
      {unsupported ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">
          Files are not available on this server.
        </p>
      ) : (
        <div
          ref={scrollRoot}
          className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto p-4 [overflow-anchor:none]"
        >
          <p className="text-xs text-muted-foreground">
            Saved project files: uploads and ticket attachments. Files that the Lead and roles write
            in their working folders are in their sessions.
            {leadSessionId && (
              <>
                {" "}
                <Link
                  to={getSessionSharePath(encodeURIComponent(leadSessionId))}
                  className="underline underline-offset-2 hover:text-foreground"
                >
                  Open the Lead's session
                </Link>
              </>
            )}
          </p>
          <nav aria-label="Folder path" className="flex flex-wrap items-center gap-1 text-sm">
            <FolderIcon className="mr-1 size-4 text-muted-foreground" />
            <Button variant="ghost" size="sm" onClick={() => changeFolder("")}>
              {projectName}
            </Button>
            {folder
              .split("/")
              .filter(Boolean)
              .map((part, index, parts) => (
                <Button
                  key={parts.slice(0, index + 1).join("/")}
                  variant="ghost"
                  size="sm"
                  onClick={() => changeFolder(parts.slice(0, index + 1).join("/"))}
                >
                  / {part}
                </Button>
              ))}
          </nav>
          {writable && creatingFolder && (
            <form
              className="flex flex-wrap items-start gap-2"
              onKeyDown={(event) => {
                if (event.key === "Escape") {
                  event.preventDefault();
                  event.stopPropagation();
                  closeFolderForm();
                }
              }}
              onSubmit={(event) => {
                event.preventDefault();
                if (newFolder.trim())
                  create.mutate({
                    name: newFolder,
                    path: folder ? `${folder}/${newFolder.trim()}` : newFolder.trim(),
                  });
              }}
            >
              <Input
                ref={newFolderInput}
                autoFocus
                aria-label="New folder name"
                placeholder="New folder name"
                value={newFolder}
                onChange={(event) => setNewFolder(event.target.value)}
                className="max-w-xs"
              />
              <Button
                type="submit"
                size="sm"
                variant="outline"
                disabled={!newFolder.trim() || create.isPending}
              >
                Create folder
              </Button>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                aria-label="Cancel folder"
                onClick={closeFolderForm}
              >
                Cancel
              </Button>
            </form>
          )}
          {writable && folder && registered.includes(folder) && (
            <div className="flex flex-col items-start gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={remove.isPending}
                onClick={() => remove.mutate(folder)}
              >
                Remove folder
              </Button>
              <p className="text-xs text-muted-foreground">
                Removes this folder if it's empty. Files and subfolders are never deleted.
              </p>
            </div>
          )}
          {create.isError && <FileError error={create.error} />}
          {remove.isError && <FileError error={remove.error} />}
          <div
            data-workspace-file-list
            style={{ ...FILE_TREE_THEME, colorScheme }}
            className="-mx-4 shrink-0"
          >
            <nav aria-label="Folders" className="empty:hidden">
              {children.map((path) => (
                <button
                  key={path}
                  type="button"
                  data-file-list-row
                  title={path.slice(path.lastIndexOf("/") + 1)}
                  aria-label={`Open folder ${path.slice(path.lastIndexOf("/") + 1)}`}
                  className="text-left"
                  style={{ width: "calc(100% - 2 * var(--trees-item-margin-x))" }}
                  onClick={() => changeFolder(path)}
                >
                  <FolderIcon data-file-list-icon className="text-muted-foreground" />
                  <span data-file-list-name className="min-w-0 flex-1">
                    {path.slice(path.lastIndexOf("/") + 1)}
                  </span>
                </button>
              ))}
            </nav>
            <FilePages query={folders} label="folders" />
            {visible.length > 0 && (
              <ProjectFileList
                projectId={projectId}
                onDeleted={(id) => {
                  onDeleted(id);
                  notifyProjectFileDeleted(projectId, id);
                }}
                files={visible}
                onOpen={openFile}
                canEdit={writable}
              />
            )}
          </div>
          {!accessLost &&
            files.isSuccess &&
            !files.hasNextPage &&
            folders.isSuccess &&
            !folders.hasNextPage &&
            visible.length === 0 &&
            children.length === 0 && (
              <p className="text-sm text-muted-foreground">This folder is empty.</p>
            )}
          <AutoFilePages
            key={`${projectId}:${folder}`}
            query={files}
            label="files"
            scrollRoot={scrollRoot}
            scopeKey={`${projectId}:${folder}`}
            accessLost={accessLost}
          />
        </div>
      )}
      {fileDialog && !accessLost && !unsupported && (
        <ProjectFileViewer
          key={fileDialog.id}
          projectId={projectId}
          fileId={fileDialog.id}
          initialAction={fileDialog.action}
          level={level}
          onClose={() => setFileDialog((current) => (current === fileDialog ? null : current))}
          onDeleted={onDeleted}
        />
      )}
    </section>
  );
}
