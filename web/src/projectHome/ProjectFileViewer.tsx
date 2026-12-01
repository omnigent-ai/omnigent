import { useCallback, useEffect, useState } from "react";
import { ArrowLeftIcon, Maximize2Icon, Minimize2Icon, XIcon } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { ESC_KEY, KeyboardShortcutTooltip } from "@/components/KeyboardShortcut";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import { getProjectFile, OPEN_PROJECT_FILE_EVENT } from "@/lib/projectTicketsApi";
import {
  parseProjectFileContentPath,
  projectFileApiPath,
  projectFileScopeId,
} from "@/lib/projectFileScope";
import { useLocation, useNavigate, useRebasePath, useSearchParams } from "@/lib/routing";
import { FileViewer } from "@/shell/FileViewer";
import { TicketLoadError } from "./TicketControls";
import { ApiError } from "@/lib/sessionsApi";
import { projectHomePath } from "./projectHomeNavigation";

/** The project home's query parameter naming the project file open in the viewer. */
export const PROJECT_FILE_PARAM = "artifact";
/** Opens the viewer full screen, as Open in new tab does; a copied link leaves it out. */
export const PROJECT_FILE_FULL_SCREEN_PARAM = "full";
const FULL_SCREEN_STORAGE_KEY = "omnigent:project-file-full-screen";

/** The app address that opens a project file in its project; it grants no access by itself. */
export function projectFileLink(
  projectId: string,
  fileId: string,
  rebasePath: (path: string) => string,
  { fullScreen = false }: { fullScreen?: boolean } = {},
): string {
  const search = new URLSearchParams({ [PROJECT_FILE_PARAM]: fileId });
  if (fullScreen) search.set(PROJECT_FILE_FULL_SCREEN_PARAM, "1");
  const path = rebasePath(`${projectHomePath(projectId)}?${search}`);
  return new URL(path, window.location.origin).toString();
}

function readFullScreenPreference(): boolean {
  try {
    return window.localStorage.getItem(FULL_SCREEN_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

function writeFullScreenPreference(on: boolean): void {
  try {
    window.localStorage.setItem(FULL_SCREEN_STORAGE_KEY, on ? "true" : "false");
  } catch {
    // Without storage the choice lasts until the viewer closes.
  }
}

/**
 * Opens project files in the session FileViewer, with review comments.
 * Project file links anywhere on the page, and `openProjectFile` calls, open here.
 */
export function ProjectFileViewerHost({ projectId }: { projectId: string | null }) {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const location = useLocation();
  const fileId = searchParams.get(PROJECT_FILE_PARAM);
  const openFullScreen = searchParams.get(PROJECT_FILE_FULL_SCREEN_PARAM) === "1";
  const backToFileId = projectFileBackTarget(location.state);

  const setFile = useCallback(
    (id: string | null, options: { push: boolean; backTo?: string }) => {
      const next = new URLSearchParams(location.search);
      if (id) next.set(PROJECT_FILE_PARAM, id);
      else {
        next.delete(PROJECT_FILE_PARAM);
        next.delete(PROJECT_FILE_FULL_SCREEN_PARAM);
      }
      next.delete("comment");
      const state = options.backTo ? { [PROJECT_FILE_BACK_STATE]: options.backTo } : null;
      navigate({ search: next.toString(), hash: location.hash }, { replace: !options.push, state });
    },
    [navigate, location.search, location.hash],
  );
  // A link from one open file to another is a step forward, so Back returns to the first.
  const openFile = useCallback(
    (id: string) => {
      if (id === fileId) return;
      if (fileId) setFile(id, { push: true, backTo: fileId });
      else setFile(id, { push: false });
    },
    [setFile, fileId],
  );
  const close = useCallback(() => setFile(null, { push: false }), [setFile]);
  const back = useCallback(() => navigate(-1), [navigate]);

  useEffect(() => {
    if (!projectId) return;
    const ownFile = (href: string) => {
      const target = parseProjectFileContentPath(href);
      return target?.projectId === projectId ? target.fileId : null;
    };
    function onOpenRequest(event: Event) {
      const id = ownFile((event as CustomEvent<{ contentPath: string }>).detail.contentPath);
      if (!id) return;
      event.preventDefault();
      openFile(id);
    }
    // Markdown links to a file's raw content open the viewer instead; a link
    // marked `download` (the viewer's own Download) still saves the file.
    function onClick(event: MouseEvent) {
      if (event.defaultPrevented || event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const anchor = (event.target as Element | null)?.closest?.("a[href]");
      if (!anchor || anchor.hasAttribute("download")) return;
      const id = ownFile(anchor.getAttribute("href")!);
      if (!id) return;
      event.preventDefault();
      openFile(id);
    }
    window.addEventListener(OPEN_PROJECT_FILE_EVENT, onOpenRequest);
    document.addEventListener("click", onClick, true);
    return () => {
      window.removeEventListener(OPEN_PROJECT_FILE_EVENT, onOpenRequest);
      document.removeEventListener("click", onClick, true);
    };
  }, [projectId, openFile]);

  if (!projectId || !fileId) return null;
  return (
    <ProjectFileDialog
      projectId={projectId}
      fileId={fileId}
      onClose={close}
      backToFileId={backToFileId}
      onBack={back}
      initialFullScreen={openFullScreen}
    />
  );
}

const PROJECT_FILE_BACK_STATE = "projectFileBack";

function projectFileBackTarget(state: unknown): string | null {
  const value = (state as Record<string, unknown> | null)?.[PROJECT_FILE_BACK_STATE];
  return typeof value === "string" ? value : null;
}

/** "Back to <file>", shown after following a link from one project file to another. */
function ProjectFileBackBar({
  projectId,
  fileId,
  onBack,
}: {
  projectId: string;
  fileId: string;
  onBack: () => void;
}) {
  const previous = useQuery({
    queryKey: ["project-file", projectId, fileId],
    queryFn: () => getProjectFile(projectFileApiPath({ projectId, fileId })),
    retry: false,
  });
  return (
    <div className="flex shrink-0 items-center border-b px-2 py-1">
      <button
        type="button"
        onClick={onBack}
        className="inline-flex min-w-0 items-center gap-1.5 rounded-md px-2 py-1 text-sm text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
      >
        <ArrowLeftIcon className="size-4 shrink-0" aria-hidden />
        <span className="truncate">Back to {previous.data?.title ?? "previous file"}</span>
      </button>
    </div>
  );
}

/** A project file in the session FileViewer, in a dialog; access is checked by the server. */
export function ProjectFileDialog({
  projectId,
  fileId,
  onClose,
  backToFileId = null,
  onBack,
  initialFullScreen = false,
}: {
  projectId: string;
  fileId: string;
  onClose: () => void;
  backToFileId?: string | null;
  onBack?: () => void;
  /** Open full screen whatever the viewer last used, as a new tab does. */
  initialFullScreen?: boolean;
}) {
  const file = useQuery({
    queryKey: ["project-file", projectId, fileId],
    queryFn: () => getProjectFile(projectFileApiPath({ projectId, fileId })),
    retry: false,
  });
  const rebasePath = useRebasePath();
  // The last choice sticks, so someone who likes files big gets them big.
  const [fullScreen, setFullScreen] = useState(
    () => initialFullScreen || readFullScreenPreference(),
  );
  const toggleFullScreen = () => {
    writeFullScreenPreference(!fullScreen);
    setFullScreen(!fullScreen);
  };
  const openInNewTab = () => {
    const link = projectFileLink(projectId, fileId, rebasePath, { fullScreen: true });
    window.open(link, "_blank", "noopener");
  };
  const fullScreenLabel = fullScreen ? "Exit full screen" : "Full screen";
  const headerEnd = (
    <>
      <KeyboardShortcutTooltip label={fullScreenLabel}>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={fullScreenLabel}
          onClick={toggleFullScreen}
        >
          {fullScreen ? <Minimize2Icon className="size-4" /> : <Maximize2Icon className="size-4" />}
        </Button>
      </KeyboardShortcutTooltip>
      <KeyboardShortcutTooltip label="Close" keys={[ESC_KEY]}>
        <Button type="button" variant="ghost" size="icon-sm" aria-label="Close" onClick={onClose}>
          <XIcon className="size-4" />
        </Button>
      </KeyboardShortcutTooltip>
    </>
  );
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        showCloseButton={false}
        aria-describedby={undefined}
        data-full-screen={fullScreen || undefined}
        className={cn(
          "flex max-w-none flex-col gap-0 overflow-hidden p-0 sm:max-w-none",
          fullScreen
            ? "h-dvh max-h-dvh w-screen rounded-none"
            : "h-[85vh] max-h-[85vh] w-[min(72rem,95vw)]",
        )}
      >
        <DialogTitle className="sr-only">{file.data?.title ?? "Project file"}</DialogTitle>
        {backToFileId && onBack ? (
          <ProjectFileBackBar projectId={projectId} fileId={backToFileId} onBack={onBack} />
        ) : null}
        {file.data ? (
          <FileViewer
            open
            frameless
            syncUrl
            agentId={null}
            conversationId={projectFileScopeId(projectId, fileId)}
            path={file.data.filename}
            title={file.data.title || file.data.filename}
            labelledActions
            fileLink={projectFileLink(projectId, fileId, rebasePath)}
            onOpenInNewTab={openInNewTab}
            headerEnd={headerEnd}
            onClose={onClose}
            onCloseTab={onClose}
          />
        ) : file.error ? (
          <TicketLoadError
            error={file.error}
            message={projectFileErrorText(file.error)}
            className="m-4"
          />
        ) : (
          <div className="flex flex-1 items-center justify-center">
            <Spinner />
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

/** A missing project reads the same as no access, so say both. */
export function projectFileErrorText(error: unknown): string {
  const status = error instanceof ApiError ? error.status : null;
  if (status === 403 || status === 404)
    return "You don't have access to this project's files, or the file was removed.";
  return error instanceof Error ? error.message : "Couldn't open the file.";
}
