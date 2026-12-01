import { useCallback, useState } from "react";
import { MoreHorizontalIcon } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Spinner } from "@/components/ui/spinner";
import { showToast } from "@/components/ui/toast";
import { useProjects } from "@/hooks/useConversations";
import { useViewerId } from "@/hooks/useViewerId";
import { getOmnigentHtmlPreviewFrame } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { projectFileApiPath } from "@/lib/projectFileScope";
import { getProject, updateProjectConfig } from "@/lib/projectsApi";
import { getProjectFile, type ProjectFile } from "@/lib/projectTicketsApi";
import { HTML_PREVIEW_SANDBOX, prepareHtmlPreviewDoc } from "@/shell/codeViewerHelpers";
import { useProjectContentViewer } from "./ProjectFileViewer";

/** Whether a project file can be a Home page: an HTML page, never a file of another kind. */
export function isHtmlProjectFile(file: Pick<ProjectFile, "filename" | "content_type">): boolean {
  const type = file.content_type?.split(";", 1)[0].trim().toLowerCase();
  return type === "text/html" || /\.html?$/i.test(file.filename);
}

/**
 * The project's Home page setting, and whether the viewer may change it: the owner can,
 * as can the project's Lead through its tools. Members see it but don't change it.
 */
export function useProjectHomeSetting(projectId: string | null) {
  const projects = useProjects();
  const viewerId = useViewerId();
  const queryClient = useQueryClient();
  const summary = projectId ? projects.data?.find((project) => project.id === projectId) : null;
  const homePageId = summary?.home_page ?? null;
  const owner = summary?.owner_user_id ?? null;
  const canChoose = !!summary && (owner === null || owner === viewerId);
  const update = useMutation({
    mutationFn: async (fileId: string | null) => {
      // The config is replaced whole, so carry the stored settings over.
      const { config } = await getProject(projectId!);
      const next = { ...config };
      delete next.home_page;
      return updateProjectConfig(projectId!, fileId ? { ...next, home_page: fileId } : next);
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void queryClient.invalidateQueries({ queryKey: ["project", projectId] });
    },
    onError: (error) =>
      showToast(error instanceof Error ? error.message : "Couldn't change the Home page"),
  });
  const setHomePage = useCallback((fileId: string | null) => update.mutate(fileId), [update]);
  return { homePageId, canChoose, setHomePage, saving: update.isPending };
}

/**
 * The Home page's file, once it's known to be an HTML file in the project. A removed
 * or non-HTML file reads as `missing`, so the project opens on its board instead.
 */
export function useProjectHomeFile(projectId: string | null, fileId: string | null) {
  const file = useQuery({
    queryKey: ["project-file", projectId, fileId],
    queryFn: () => getProjectFile(projectFileApiPath({ projectId: projectId!, fileId: fileId! })),
    enabled: !!projectId && !!fileId,
    retry: false,
    staleTime: 30_000,
  });
  if (!projectId || !fileId) return { status: "none" as const, file: null };
  if (file.isPending) return { status: "loading" as const, file: null };
  if (file.data && isHtmlProjectFile(file.data))
    return { status: "ready" as const, file: file.data };
  return { status: "missing" as const, file: null };
}

/** The Home page: the chosen HTML file, rendered in the same sandbox as the file viewer's. */
export function ProjectHomePageView({
  projectId,
  file,
  canChoose,
  onStopUsing,
}: {
  projectId: string;
  file: ProjectFile | null;
  canChoose: boolean;
  onStopUsing: () => void;
}) {
  const viewer = useProjectContentViewer();
  const content = useQuery({
    queryKey: ["project-file-content", projectId, file?.id, file?.updated_at ?? file?.created_at],
    queryFn: async ({ signal }) => {
      const response = await authenticatedFetch(file!.url, { signal });
      if (!response.ok) throw new Error(`${response.status} ${response.statusText}`);
      return response.text();
    },
    enabled: !!file,
    staleTime: 30_000,
  });
  const name = file ? file.title || file.filename : "";
  return (
    <div className="mx-4 mb-4 flex min-h-0 flex-1 flex-col" data-testid="project-home">
      <div className="flex shrink-0 items-center gap-2 pb-2">
        <p className="min-w-0 flex-1 truncate text-xs text-muted-foreground">
          {file ? (
            <>
              <span className="font-medium text-foreground">{name}</span>
              {name !== file.filename && <span> · {file.filename}</span>}
            </>
          ) : null}
        </p>
        {file && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() =>
              viewer.open({
                kind: "file",
                projectId,
                fileId: file.id,
                contentPath: `${projectFileApiPath({ projectId, fileId: file.id })}/content`,
              })
            }
          >
            Open
          </Button>
        )}
        {canChoose && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button type="button" variant="ghost" size="icon-sm" aria-label="Home page options">
                <MoreHorizontalIcon className="size-4" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem onSelect={onStopUsing}>Stop using as Home page</DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </div>
      <div className="relative min-h-0 flex-1 overflow-hidden rounded-xl border border-border bg-background">
        {content.data !== undefined ? (
          <HomeFrame html={content.data} title={name} />
        ) : content.isError ? (
          <p className="p-6 text-sm text-muted-foreground">Couldn&apos;t load the Home page.</p>
        ) : (
          <div className="flex h-full items-center justify-center">
            <Spinner aria-label="Loading the Home page" />
          </div>
        )}
      </div>
      {viewer.dialog}
    </div>
  );
}

/** Untrusted project HTML: an opaque-origin sandbox, or the embedding host's own frame. */
function HomeFrame({ html, title }: { html: string; title: string }) {
  const HostFrame = getOmnigentHtmlPreviewFrame();
  const [, setFrame] = useState<HTMLIFrameElement | null>(null);
  const document = prepareHtmlPreviewDoc(html);
  if (HostFrame)
    return <HostFrame htmlContent={document} iframeRef={setFrame} onLoad={() => undefined} />;
  return (
    <iframe
      srcDoc={document}
      sandbox={HTML_PREVIEW_SANDBOX}
      title={title || "Home page"}
      className="h-full w-full border-0"
    />
  );
}
