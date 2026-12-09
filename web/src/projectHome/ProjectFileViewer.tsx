import { useCallback, useEffect, useState, type ReactNode } from "react";
import {
  ArrowLeftIcon,
  Maximize2Icon,
  MessageSquareIcon,
  Minimize2Icon,
  TicketIcon,
  XIcon,
} from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { ESC_KEY, KeyboardShortcutTooltip } from "@/components/KeyboardShortcut";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import {
  getProjectFile,
  getTicket,
  OPEN_PROJECT_FILE_EVENT,
  ticketNumberLabel,
} from "@/lib/projectTicketsApi";
import {
  parseProjectContentLink,
  projectFileApiPath,
  projectFileScopeId,
  type ProjectContentKind,
  type ProjectContentTarget,
} from "@/lib/projectFileScope";
import { Link, useLocation, useNavigate, useRebasePath, useSearchParams } from "@/lib/routing";
import { FileViewer } from "@/shell/FileViewer";
import { TicketLoadError } from "./TicketControls";
import { ApiError } from "@/lib/sessionsApi";
import { projectHomePath, TICKET_COMPOSE_PARAM } from "./projectHomeNavigation";

/** The project home's query parameter naming the project file open in the viewer. */
export const PROJECT_FILE_PARAM = "artifact";
/** The project home's query parameter naming the ticket attachment open in the viewer. */
export const PROJECT_ATTACHMENT_PARAM = "attachment";
/** Opens the viewer full screen, as Open in new tab does; a copied link leaves it out. */
export const PROJECT_FILE_FULL_SCREEN_PARAM = "full";
const FULL_SCREEN_STORAGE_KEY = "omnigent:project-file-full-screen";
const CONTENT_PARAM: Record<ProjectContentKind, string> = {
  file: PROJECT_FILE_PARAM,
  attachment: PROJECT_ATTACHMENT_PARAM,
};

/** What the viewer has open: a project file or a ticket attachment. */
interface OpenContent {
  kind: ProjectContentKind;
  fileId: string;
}

/**
 * The app address that opens a project file or ticket attachment in its project; it
 * grants no access by itself. It opens over its ticket when that's known.
 */
export function projectFileLink(
  projectId: string,
  fileId: string,
  rebasePath: (path: string) => string,
  {
    fullScreen = false,
    kind = "file",
    ticketId = null,
  }: { fullScreen?: boolean; kind?: ProjectContentKind; ticketId?: string | null } = {},
): string {
  const search = new URLSearchParams();
  if (ticketId) search.set("ticket", ticketId);
  search.set(CONTENT_PARAM[kind], fileId);
  if (fullScreen) search.set(PROJECT_FILE_FULL_SCREEN_PARAM, "1");
  const path = rebasePath(`${projectHomePath(projectId)}?${search}`);
  return new URL(path, window.location.origin).toString();
}

function projectContentQueryKey(projectId: string, fileId: string, kind: ProjectContentKind) {
  return kind === "file"
    ? ["project-file", projectId, fileId]
    : ["project-file", projectId, fileId, kind];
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
 * Opens project files, with review comments, and ticket attachments in the session
 * FileViewer. Their links anywhere on the page, and `openProjectFile` calls, open here.
 */
export function ProjectFileViewerHost({ projectId }: { projectId: string | null }) {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const location = useLocation();
  const fileParam = searchParams.get(PROJECT_FILE_PARAM);
  const attachmentParam = searchParams.get(PROJECT_ATTACHMENT_PARAM);
  const openKind: ProjectContentKind = fileParam ? "file" : "attachment";
  const openId = fileParam ?? attachmentParam;
  const openFullScreen = searchParams.get(PROJECT_FILE_FULL_SCREEN_PARAM) === "1";
  const backTo = projectFileBackTarget(location.state);

  const setContent = useCallback(
    (content: OpenContent | null, options: { push: boolean; backTo?: OpenContent }) => {
      const next = new URLSearchParams(location.search);
      next.delete(PROJECT_FILE_PARAM);
      next.delete(PROJECT_ATTACHMENT_PARAM);
      if (content) next.set(CONTENT_PARAM[content.kind], content.fileId);
      else next.delete(PROJECT_FILE_FULL_SCREEN_PARAM);
      next.delete("comment");
      const state = options.backTo ? { [PROJECT_FILE_BACK_STATE]: options.backTo } : null;
      navigate({ search: next.toString(), hash: location.hash }, { replace: !options.push, state });
    },
    [navigate, location.search, location.hash],
  );
  // A link from one open file to another is a step forward, so Back returns to the first.
  const openContent = useCallback(
    (content: OpenContent) => {
      if (content.fileId === openId && content.kind === openKind) return;
      if (openId) setContent(content, { push: true, backTo: { kind: openKind, fileId: openId } });
      else setContent(content, { push: false });
    },
    [setContent, openId, openKind],
  );
  const close = useCallback(() => setContent(null, { push: false }), [setContent]);
  const back = useCallback(() => navigate(-1), [navigate]);

  useEffect(() => {
    if (!projectId) return;
    const ownContent = (href: string): OpenContent | null => {
      const target = parseProjectContentLink(href);
      return target?.projectId === projectId ? { kind: target.kind, fileId: target.fileId } : null;
    };
    function onOpenRequest(event: Event) {
      const content = ownContent(
        (event as CustomEvent<{ contentPath: string }>).detail.contentPath,
      );
      if (!content) return;
      event.preventDefault();
      openContent(content);
    }
    // Markdown links to a file's raw content open the viewer instead; a link
    // marked `download` (the viewer's own Download) still saves the file.
    function onClick(event: MouseEvent) {
      if (event.defaultPrevented || event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const anchor = (event.target as Element | null)?.closest?.("a[href]");
      if (!anchor || anchor.hasAttribute("download")) return;
      const content = ownContent(anchor.getAttribute("href")!);
      if (!content) return;
      event.preventDefault();
      openContent(content);
    }
    window.addEventListener(OPEN_PROJECT_FILE_EVENT, onOpenRequest);
    document.addEventListener("click", onClick, true);
    return () => {
      window.removeEventListener(OPEN_PROJECT_FILE_EVENT, onOpenRequest);
      document.removeEventListener("click", onClick, true);
    };
  }, [projectId, openContent]);

  const ticketParam = searchParams.get("ticket");
  // A shared link that lands on a ticket's file opens that ticket beneath it, so the
  // reader sees where the file belongs. Opening a file from within the app leaves it.
  const landed = location.key === "default";
  const openTicket = useCallback(
    (fileTicketId: string) => {
      if (!landed || ticketParam) return;
      const next = new URLSearchParams(location.search);
      next.set("ticket", fileTicketId);
      navigate({ search: next.toString(), hash: location.hash }, { replace: true });
    },
    [landed, ticketParam, location.search, location.hash, navigate],
  );

  if (!projectId || !openId) return null;
  return (
    <ProjectFileDialog
      projectId={projectId}
      fileId={openId}
      kind={openKind}
      onClose={close}
      backTo={backTo}
      onBack={back}
      initialFullScreen={openFullScreen}
      ticketId={ticketParam}
      onFileTicket={openTicket}
    />
  );
}

/**
 * Opens a project file or ticket attachment in the project page's viewer, or, off
 * that page, in a dialog of its own. Render `dialog` where the opener lives.
 */
export function useProjectContentViewer(): {
  open: (target: ProjectContentTarget) => void;
  dialog: ReactNode;
} {
  const [target, setTarget] = useState<ProjectContentTarget | null>(null);
  const open = useCallback((next: ProjectContentTarget) => {
    const request = new CustomEvent(OPEN_PROJECT_FILE_EVENT, {
      cancelable: true,
      detail: { contentPath: next.contentPath },
    });
    if (window.dispatchEvent(request)) setTarget(next);
  }, []);
  const dialog = target ? (
    <ProjectFileDialog
      projectId={target.projectId}
      fileId={target.fileId}
      kind={target.kind}
      onClose={() => setTarget(null)}
    />
  ) : null;
  return { open, dialog };
}

const PROJECT_FILE_BACK_STATE = "projectFileBack";

function projectFileBackTarget(state: unknown): OpenContent | null {
  const value = (state as Record<string, unknown> | null)?.[PROJECT_FILE_BACK_STATE];
  // Entries from before attachments opened here name a project file by its ID alone.
  if (typeof value === "string") return { kind: "file", fileId: value };
  const content = value as Partial<OpenContent> | null | undefined;
  return typeof content?.fileId === "string" &&
    (content.kind === "file" || content.kind === "attachment")
    ? { kind: content.kind, fileId: content.fileId }
    : null;
}

/** "On T-n: <title>", for a file that belongs to a ticket, with the way to comment there. */
function ProjectFileTicketBar({ projectId, ticketId }: { projectId: string; ticketId: string }) {
  const ticket = useQuery({
    queryKey: ["project-tickets", projectId, ticketId],
    queryFn: () => getTicket(projectId, ticketId),
    retry: false,
    staleTime: 30_000,
  });
  const ticketPath = (compose: boolean) => {
    const search = new URLSearchParams({ ticket: ticketId });
    if (compose) search.set(TICKET_COMPOSE_PARAM, "1");
    return `${projectHomePath(projectId)}?${search}`;
  };
  // Without the ticket, for example one that was deleted, the file shows on its own.
  if (!ticket.data) return null;
  const label = ticket.data.number != null ? `${ticketNumberLabel(ticket.data.number)}: ` : "";
  return (
    <div
      className="flex shrink-0 items-center gap-2 border-b bg-muted/40 px-3 py-1.5 text-sm"
      data-testid="project-file-ticket-bar"
    >
      <TicketIcon className="size-4 shrink-0 text-muted-foreground" aria-hidden />
      <span className="shrink-0 text-muted-foreground">On</span>{" "}
      <Link
        to={ticketPath(false)}
        className="min-w-0 truncate font-medium text-foreground underline-offset-4 hover:underline"
      >
        {label}
        {ticket.data.title}
      </Link>
      <Button asChild variant="outline" size="sm" className="ml-auto shrink-0">
        <Link to={ticketPath(true)} componentId="project_file.ticket_comment">
          <MessageSquareIcon aria-hidden />
          Comment on the ticket
        </Link>
      </Button>
    </div>
  );
}

/** "Back to <file>", shown after following a link from one project file to another. */
function ProjectFileBackBar({
  projectId,
  content,
  onBack,
}: {
  projectId: string;
  content: OpenContent;
  onBack: () => void;
}) {
  const { fileId, kind } = content;
  const previous = useQuery({
    queryKey: projectContentQueryKey(projectId, fileId, kind),
    queryFn: () => getProjectFile(projectFileApiPath({ projectId, fileId, kind })),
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
        <span className="truncate">
          Back to {previous.data?.title || previous.data?.filename || "previous file"}
        </span>
      </button>
    </div>
  );
}

/** A project file in the session FileViewer, in a dialog; access is checked by the server. */
export function ProjectFileDialog({
  projectId,
  fileId,
  kind = "file",
  onClose,
  backTo = null,
  onBack,
  initialFullScreen = false,
  ticketId = null,
  onFileTicket,
}: {
  projectId: string;
  fileId: string;
  kind?: ProjectContentKind;
  onClose: () => void;
  backTo?: OpenContent | null;
  onBack?: () => void;
  /** Open full screen whatever the viewer last used, as a new tab does. */
  initialFullScreen?: boolean;
  /** The ticket open beneath an attachment, so its link reopens that ticket too. */
  ticketId?: string | null;
  /** Told the ticket a project file belongs to, once the file is read. */
  onFileTicket?: (ticketId: string) => void;
}) {
  const file = useQuery({
    queryKey: projectContentQueryKey(projectId, fileId, kind),
    queryFn: () => getProjectFile(projectFileApiPath({ projectId, fileId, kind })),
    retry: false,
  });
  const rebasePath = useRebasePath();
  // A project file names its own ticket; an attachment's comes from the page.
  const fileTicketId = kind === "file" ? (file.data?.ticket_id ?? null) : ticketId;
  const linkOptions = { kind, ticketId: fileTicketId ?? ticketId };
  useEffect(() => {
    if (kind === "file" && fileTicketId) onFileTicket?.(fileTicketId);
  }, [kind, fileTicketId, onFileTicket]);
  // The last choice sticks, so someone who likes files big gets them big.
  const [fullScreen, setFullScreen] = useState(
    () => initialFullScreen || readFullScreenPreference(),
  );
  const toggleFullScreen = () => {
    writeFullScreenPreference(!fullScreen);
    setFullScreen(!fullScreen);
  };
  const openInNewTab = () => {
    const link = projectFileLink(projectId, fileId, rebasePath, {
      ...linkOptions,
      fullScreen: true,
    });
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
        <DialogTitle className="sr-only">
          {file.data?.title ||
            file.data?.filename ||
            (kind === "attachment" ? "Ticket attachment" : "Project file")}
        </DialogTitle>
        {backTo && onBack ? (
          <ProjectFileBackBar projectId={projectId} content={backTo} onBack={onBack} />
        ) : null}
        {fileTicketId ? (
          <ProjectFileTicketBar projectId={projectId} ticketId={fileTicketId} />
        ) : null}
        {file.data ? (
          <FileViewer
            open
            frameless
            syncUrl
            agentId={null}
            conversationId={projectFileScopeId(projectId, fileId, kind)}
            path={file.data.filename}
            title={file.data.title || file.data.filename}
            labelledActions
            fileLink={projectFileLink(projectId, fileId, rebasePath, linkOptions)}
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
