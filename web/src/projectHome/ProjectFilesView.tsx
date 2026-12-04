import { useState } from "react";
import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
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
import { useSearchParams, useReplaceSearchParams } from "@/lib/routing";
import {
  FileError,
  FilePages,
  ProjectFileList,
  ProjectFileUpload,
  fileReadDenied,
  refreshProjectFileLists,
} from "./ProjectFiles";
import { ProjectFileViewer } from "./ProjectFileViewer";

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
}: {
  projectId: string;
  projectName: string;
  canEdit: boolean;
  level: number;
}) {
  const [search] = useSearchParams();
  const replaceSearch = useReplaceSearchParams();
  const folder = search.get("folder") ?? "";
  const [fileId, setFileId] = useState<string | null>(null);
  const [newFolder, setNewFolder] = useState("");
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
  const changeFolder = (path: string) => {
    const next = new URLSearchParams(search);
    if (path) next.set("folder", path);
    else next.delete("folder");
    replaceSearch(next);
  };
  const create = useMutation({
    mutationFn: () =>
      createProjectFolder(projectId, folder ? `${folder}/${newFolder.trim()}` : newFolder.trim()),
    onSuccess: () => {
      setNewFolder("");
      void refresh();
    },
  });
  const remove = useMutation({
    mutationFn: (path: string) => deleteProjectFolder(projectId, path),
    onSuccess: (_result, path) => {
      if (folder === path) changeFolder(path.slice(0, Math.max(0, path.lastIndexOf("/"))));
      void refresh();
    },
  });
  if (factoryFilesUnsupported(files.error) || factoryFilesUnsupported(folders.error)) {
    return (
      <section aria-label="Project files" className="p-4">
        <p role="status" className="text-sm text-muted-foreground">
          Files are not available on this server.
        </p>
      </section>
    );
  }
  return (
    <section
      aria-label="Project files"
      className="flex min-h-0 min-w-0 flex-1 flex-col gap-4 overflow-auto p-4"
    >
      <div className="flex flex-wrap items-center gap-2">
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
        {canEdit && !accessLost && <ProjectFileUpload projectId={projectId} folder={folder} />}
      </div>
      {canEdit && !accessLost && (
        <form
          className="flex flex-wrap items-start gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            if (newFolder.trim()) create.mutate();
          }}
        >
          <Input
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
          {folder && registered.includes(folder) && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={remove.isPending}
              onClick={() => remove.mutate(folder)}
            >
              Remove folder placeholder
            </Button>
          )}
        </form>
      )}
      {canEdit && !accessLost && folder && registered.includes(folder) && (
        <p className="text-xs text-muted-foreground">
          Removing a folder placeholder keeps its files and subfolders.
        </p>
      )}
      {create.isError && <FileError error={create.error} />}
      {remove.isError && <FileError error={remove.error} />}
      <nav aria-label="Folders" className="flex flex-wrap gap-2">
        {children.map((path) => (
          <Button key={path} variant="outline" size="sm" onClick={() => changeFolder(path)}>
            📁 {path.slice(path.lastIndexOf("/") + 1)}
          </Button>
        ))}
      </nav>
      <FilePages query={folders} label="folders" />
      {visible.length > 0 && <ProjectFileList files={visible} onOpen={setFileId} />}
      {!files.isPending && !files.isError && visible.length === 0 && (
        <p className="text-sm text-muted-foreground">No files loaded in this folder.</p>
      )}
      <FilePages query={files} label="files" />
      {fileId && !accessLost && (
        <ProjectFileViewer
          key={fileId}
          projectId={projectId}
          fileId={fileId}
          level={level}
          onClose={() => setFileId(null)}
        />
      )}
    </section>
  );
}
