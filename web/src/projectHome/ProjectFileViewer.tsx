import { UNSAFE_NavigationContext } from "react-router-dom";
import { isIOSShell } from "@/lib/nativeBridge";
import { FileViewer } from "@/shell/FileViewer";
import { FileViewerContext } from "@/shell/FileViewerContext";
import {
  ProjectFileScopeContext,
  isViewerLinkActivation,
  projectFileScopeId,
} from "./projectFileViewerScope";
import { saveProjectFileDraft } from "./projectFileDrafts";
import { useWorkspaceDraftOwner } from "@/lib/workspaceDraftOwner";
import { useParams, useSearchParams, useRebasePath, useLocation } from "@/lib/routing";
import { projectHomePath } from "./projectHomeNavigation";
import { stripBasePath, withBasePath } from "@/lib/basePath";
import { Maximize2Icon, Minimize2Icon, XIcon } from "lucide-react";
import {
  useLayoutEffect,
  useEffect,
  useMemo,
  useState,
  useRef,
  useCallback,
  useContext,
} from "react";
import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  canEditBoard,
  deleteProjectFile,
  factoryKeys,
  getProjectFile,
  listProjectFileComments,
  moveProjectFile,
  type ProjectFile,
} from "@/lib/factoryApi";
import { isProjectTextFile } from "@/lib/attachments";
import { classifyImage, mimeEssence } from "@/lib/imageSource";
import { safeProjectLinkUrl } from "@/lib/projectLinkUrl";
import {
  FileError,
  ProjectLinkMenu,
  fileReadDenied,
  refreshProjectFileLists,
  type ProjectFileAction,
} from "./ProjectFiles";
import { ProjectLinkForm } from "./ProjectLinks";
import { useFactoryFeature } from "./useFactoryProject";

import { allowedVideoType } from "@/lib/videoFetch";
import { FACTORY_MEDIA_MAX_BYTES } from "./factoryTicketMediaFormat";

const TEXT_PREVIEW_MAX_BYTES = 2 * 1024 * 1024;
const PDF_PREVIEW_MAX_BYTES = 8 * 1024 * 1024;
const IMAGE_PREVIEW_MAX_BYTES = 10 * 1024 * 1024;

/** Match the server's canonical folder names; validation stays with the server. */
function normalizeFolderPath(path: string): string {
  // Python's str.strip includes information separators and does not strip a BOM.
  const whitespace = (character: string) =>
    /\p{White_Space}/u.test(character) ||
    (character.charCodeAt(0) >= 0x1c && character.charCodeAt(0) <= 0x1f);
  return path
    .replaceAll("\\", "/")
    .split("/")
    .map((part) => {
      const normalized = part.normalize("NFC");
      let start = 0;
      let end = normalized.length;
      while (start < end && whitespace(normalized[start])) start++;
      while (end > start && whitespace(normalized[end - 1])) end--;
      return normalized.slice(start, end);
    })
    .filter(Boolean)
    .join("/");
}

interface ProjectFileViewerProps {
  projectId: string;
  fileId: string;
  level: number;
  onClose: () => void;
  onDeleted: (fileId: string) => void;
  initialAction?: ProjectFileAction;
}
const OPEN_PROJECT_FILE = "omnigent:open-project-file-viewer";

/** Existing Files and ticket entry points delegate to the page's one viewer when present. */
export function ProjectFileViewer(props: ProjectFileViewerProps) {
  const latest = useRef(props);
  latest.current = props;
  const [hosted, setHosted] = useState<boolean | null>(null);
  useEffect(() => {
    const request = new CustomEvent<ProjectFileViewerProps>(OPEN_PROJECT_FILE, {
      cancelable: true,
      detail: {
        ...latest.current,
        onClose: () => latest.current.onClose(),
        onDeleted: (id) => latest.current.onDeleted(id),
      },
    });
    window.dispatchEvent(request);
    setHosted(request.defaultPrevented);
  }, [props.projectId, props.fileId, props.initialAction]);
  return hosted === false ? <ProjectFileDialog {...props} /> : null;
}

/** Keep project content mounted until its existing unsaved-changes guard accepts navigation. */
function useProjectFileRouteGuard(
  leaveGuard: { current: (() => Promise<"leave" | "cancel">) | null },
  writePending: boolean,
) {
  const context = useContext(UNSAFE_NavigationContext);
  const location = useLocation();
  const current = useRef({ leaveGuard, writePending });
  current.current = { leaveGuard, writePending };
  const accepted = useRef({ url: window.location.href, state: window.history.state });
  useLayoutEffect(() => {
    accepted.current = { url: window.location.href, state: window.history.state };
  }, [location]);

  useLayoutEffect(() => {
    if (!context) return;
    const navigator = context.navigator;
    const originalPush = navigator.push;
    const originalReplace = navigator.replace;
    const originalGo = navigator.go;
    let disposed = false;
    let replaying: number | null = null;
    interface Attempt {
      apply: () => void;
      restoring: boolean;
      asked: boolean;
      allowed?: boolean;
    }
    let attempt: Attempt | null = null;
    const check = async () =>
      !current.current.writePending &&
      (!current.current.leaveGuard.current ||
        (await current.current.leaveGuard.current()) === "leave");
    const finish = (request: Attempt) => {
      if (disposed || attempt !== request || request.restoring || request.allowed === undefined)
        return;
      attempt = null;
      if (request.allowed) request.apply();
    };
    const ask = (request: Attempt) => {
      if (request.asked) {
        finish(request);
        return;
      }
      request.asked = true;
      void check().then((allowed) => {
        request.allowed = allowed;
        finish(request);
      });
    };
    const run = (apply: () => void) => {
      if (attempt || disposed) return;
      if (!current.current.leaveGuard.current && !current.current.writePending) {
        apply();
        return;
      }
      attempt = { apply, restoring: false, asked: false };
      ask(attempt);
    };
    const push: typeof navigator.push = (...args) => run(() => originalPush.apply(navigator, args));
    const replace: typeof navigator.replace = (...args) =>
      run(() => originalReplace.apply(navigator, args));
    const go: typeof navigator.go = (...args) => run(() => originalGo.apply(navigator, args));
    navigator.push = push;
    navigator.replace = replace;
    navigator.go = go;

    const onPop = (event: PopStateEvent) => {
      const index = window.history.state?.idx;
      if (replaying !== null && index === replaying) {
        replaying = null;
        return;
      }
      if (!attempt && !current.current.leaveGuard.current && !current.current.writePending) return;
      event.stopImmediatePropagation();
      const previous = accepted.current;
      const indexed = typeof index === "number" && typeof previous.state?.idx === "number";
      if (!attempt) {
        const destination = new URL(window.location.href);
        const state = event.state?.usr;
        const apply = indexed
          ? () => {
              replaying = index;
              window.history.go(index - previous.state.idx);
            }
          : () =>
              originalReplace.call(
                navigator,
                {
                  pathname: destination.pathname,
                  search: destination.search,
                  hash: destination.hash,
                },
                state,
              );
        attempt = { apply, restoring: true, asked: false };
      }
      // Every extra Back while a question is open returns to the same accepted entry.
      // A decision waits for that restoration before replaying its original destination.
      if (indexed && index !== previous.state.idx) {
        attempt.restoring = true;
        window.history.go(previous.state.idx - index);
      } else {
        if (!indexed) window.history.pushState(previous.state, "", previous.url);
        attempt.restoring = false;
        ask(attempt);
      }
    };
    window.addEventListener("popstate", onPop, true);
    return () => {
      disposed = true;
      window.removeEventListener("popstate", onPop, true);
      if (navigator.push === push) navigator.push = originalPush;
      if (navigator.replace === replace) navigator.replace = originalReplace;
      if (navigator.go === go) navigator.go = originalGo;
    };
  }, [context]);
}

interface ProjectReadRefusal {
  error: Error;
  queryHash: string;
  refusedAt: number;
}

/** The project home URL that opens one file in the viewer, under the deployment prefix. */
function projectFileViewerUrl(
  rebasePath: (path: string) => string,
  projectName: string | undefined,
  projectId: string,
  fileId: string,
): URL {
  const link = new URL(
    withBasePath(rebasePath(projectHomePath(projectName ?? projectId, projectId))),
    window.location.origin,
  );
  link.searchParams.set("artifact", fileId);
  return link;
}

function ProjectFileDialog({
  projectId,
  fileId,
  level,
  onClose,
  onDeleted,
  initialAction = "view",
  navigationGuard,
  projectReadRefusal: incomingProjectReadRefusal,
  hostAccessLost = false,
  onOpenLink,
  pendingComment,
  commentActivation,
}: ProjectFileViewerProps & {
  navigationGuard?: { current: (() => Promise<boolean>) | null };
  projectReadRefusal?: ProjectReadRefusal;
  hostAccessLost?: boolean;
  onOpenLink?: (href: string) => boolean;
  pendingComment?: { current: ((targetFileId: string) => boolean) | null };
  commentActivation?: number;
}) {
  const hostReadError = useMemo(() => new Error("Project access is unavailable."), []);
  const previousHostAccessLost = useRef(hostAccessLost);
  const [hostRecoveryRevision, setHostRecoveryRevision] = useState(0);
  useLayoutEffect(() => {
    if (previousHostAccessLost.current && !hostAccessLost)
      setHostRecoveryRevision((revision) => revision + 1);
    previousHostAccessLost.current = hostAccessLost;
  }, [hostAccessLost]);
  const [retainedProjectReadRefusal, setRetainedProjectReadRefusal] = useState(
    incomingProjectReadRefusal,
  );
  useLayoutEffect(() => {
    if (incomingProjectReadRefusal) setRetainedProjectReadRefusal(incomingProjectReadRefusal);
  }, [incomingProjectReadRefusal]);
  const projectReadRefusal = incomingProjectReadRefusal ?? retainedProjectReadRefusal;
  const projectReadError = projectReadRefusal?.error;
  const owner = useWorkspaceDraftOwner();
  const [dialogOpen, setDialogOpen] = useState(true);
  const closing = useRef(false);
  const returnFocus = useRef(
    document.activeElement instanceof HTMLElement ? document.activeElement : null,
  );
  const focusMovedAfterClose = useRef(false);
  useEffect(() => {
    const rememberFocus = (event: FocusEvent) => {
      if (
        closing.current &&
        event.target instanceof HTMLElement &&
        !event.target.closest('[role="dialog"]')
      )
        focusMovedAfterClose.current = true;
    };
    document.addEventListener("focusin", rememberFocus);
    return () => document.removeEventListener("focusin", rememberFocus);
  }, []);
  const [portalContainer, setPortalContainer] = useState<HTMLDivElement | null>(null);
  const leaveGuard = useRef<(() => Promise<"leave" | "cancel">) | null>(null);
  const close = async () => {
    if (writePending) return;
    if (!leaveGuard.current || (await leaveGuard.current()) === "leave") {
      closing.current = true;
      setDialogOpen(false);
    }
  };
  const registerLeaveGuard = useCallback((guard: () => Promise<"leave" | "cancel">) => {
    leaveGuard.current = guard;
    return () => {
      if (leaveGuard.current === guard) leaveGuard.current = null;
    };
  }, []);
  const [fullScreen, setFullScreen] = useState(
    () => new URLSearchParams(window.location.search).get("full") === "1",
  );
  const file = useQuery({
    queryKey: factoryKeys.file(projectId, fileId),
    queryFn: () => getProjectFile(projectId, fileId),
    retry: false,
  });
  const client = useQueryClient();
  const acknowledgedProjectReadRefusal = useRef<ProjectReadRefusal | undefined>(undefined);
  const [linkReadRefused, setLinkReadRefused] = useState(false);
  const recovery = useMutation({
    retry: false,
    onSuccess: () => setLinkReadRefused(false),
    mutationFn: async (refusal: ProjectReadRefusal | undefined) => {
      const key = factoryKeys.file(projectId, fileId);
      const content = client
        .getQueryCache()
        .find({ queryKey: [...key, "content", "viewer"], exact: true });
      const comments = client.getQueryCache().find({ queryKey: [...key, "comments"], exact: true });
      let failure: unknown;
      if (content?.isActive()) {
        try {
          await client.fetchQuery({
            ...content.options,
            queryKey: content.queryKey,
            staleTime: 0,
            retry: false,
          });
        } catch (error) {
          failure = error;
        }
      }
      if (comments?.isActive()) {
        try {
          await client.fetchInfiniteQuery({
            queryKey: [...key, "comments"],
            queryFn: ({ pageParam }) => listProjectFileComments(projectId, fileId, pageParam),
            initialPageParam: null as string | null,
            getNextPageParam: (page) => page.next_cursor,
            pages: 1,
            staleTime: 0,
            retry: false,
          });
        } catch (error) {
          failure ??= error;
        }
      }
      try {
        await client.fetchQuery({
          queryKey: key,
          queryFn: () => getProjectFile(projectId, fileId),
          staleTime: 0,
          retry: false,
        });
      } catch (error) {
        failure ??= error;
      }
      if (failure) throw failure instanceof Error ? failure : new Error(String(failure));
      acknowledgedProjectReadRefusal.current = refusal;
      return Date.now();
    },
  });
  const { mutate: recoverRead } = recovery;
  const retryRead = useCallback(
    () => recoverRead(projectReadRefusal),
    [recoverRead, projectReadRefusal],
  );
  const revalidateReadDenial = useCallback(
    (refusedAt = Infinity) => {
      const state = client.getQueryState(factoryKeys.file(projectId, fileId));
      if (Math.max(state?.dataUpdatedAt ?? 0, state?.errorUpdatedAt ?? 0) < refusedAt)
        void client.refetchQueries({ queryKey: factoryKeys.file(projectId, fileId), exact: true });
    },
    [client, projectId, fileId],
  );
  const projectReadRefused =
    !!projectReadRefusal && projectReadRefusal !== acknowledgedProjectReadRefusal.current;
  useLayoutEffect(() => {
    if (fileReadDenied(file.error) || fileReadDenied(recovery.error)) setLinkReadRefused(true);
  }, [file.error, recovery.error]);
  const accessLost =
    hostAccessLost ||
    fileReadDenied(file.error) ||
    projectReadRefused ||
    linkReadRefused ||
    fileReadDenied(recovery.error);
  const documentKey = JSON.stringify([owner, projectId, fileId]);
  const writePending =
    useIsMutating({
      mutationKey: [...factoryKeys.file(projectId, fileId), "write"],
      exact: true,
    }) > 0;
  useProjectFileRouteGuard(leaveGuard, writePending);
  useEffect(() => {
    if (!navigationGuard) return;
    navigationGuard.current = async () =>
      !writePending && (!leaveGuard.current || (await leaveGuard.current()) === "leave");
    return () => {
      navigationGuard.current = null;
    };
  }, [navigationGuard, writePending]);
  return (
    <Dialog
      open={dialogOpen}
      onOpenChange={(open) => {
        if (!open && !writePending) void close();
      }}
    >
      <DialogContent
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          if (closing.current) {
            if (!focusMovedAfterClose.current && document.activeElement === document.body)
              returnFocus.current?.focus();
            onClose();
          }
        }}
        style={
          file.data?.type !== "link" && initialAction === "view"
            ? {
                // Selection portals use viewport coordinates inside this modal.
                translate: "none",
                transform: "none",
                backdropFilter: "none",
                WebkitBackdropFilter: "none",
                width: fullScreen ? "100vw" : "min(95vw, 72rem)",
                maxWidth: fullScreen ? "none" : "95vw",
                left: fullScreen ? 0 : "calc((100vw - min(95vw, 72rem)) / 2)",
                top: fullScreen
                  ? 0
                  : isIOSShell()
                    ? "calc(var(--omnigent-safe-top, 0px) + 0.5rem)"
                    : "7.5vh",
              }
            : undefined
        }
        className={
          file.data?.type === "link" || initialAction !== "view"
            ? "flex max-h-[85vh] max-w-[95vw] flex-col overflow-y-auto sm:max-w-md"
            : fullScreen
              ? "flex h-dvh w-screen max-w-none flex-col gap-0 overflow-hidden rounded-none p-0 sm:max-w-none"
              : "flex h-[85vh] max-w-[95vw] flex-col gap-0 overflow-hidden p-0 sm:max-w-6xl"
        }
        showCloseButton={(file.data?.type === "link" || !file.data || accessLost) && !writePending}
      >
        {(file.data?.type === "link" || !file.data || accessLost) && (
          <DialogHeader>
            <DialogTitle>
              {!accessLost &&
              canEditBoard(level) &&
              initialAction !== "view" &&
              initialAction !== "details"
                ? initialAction === "rename"
                  ? "Rename link"
                  : initialAction === "move"
                    ? "Move link"
                    : initialAction === "delete"
                      ? "Delete link"
                      : "Edit link"
                : !accessLost && (file.data?.title || file.data?.filename)
                  ? file.data.title || file.data.filename
                  : initialAction === "details"
                    ? "Link"
                    : "File"}
            </DialogTitle>
            <DialogDescription>
              {!accessLost &&
              file.data?.type === "link" &&
              ["move", "delete"].includes(initialAction)
                ? file.data.title || file.data.filename
                : !accessLost && file.data?.description
                  ? file.data.description
                  : file.data?.type === "link"
                    ? "Saved link"
                    : "Project file preview and comments"}
            </DialogDescription>
          </DialogHeader>
        )}
        <div
          ref={setPortalContainer}
          data-project-file-selection-actions=""
          data-pdf-comment-actions=""
          className="pointer-events-none absolute inset-0 [&>*]:pointer-events-auto"
        />
        {file.isPending && <p role="status">Loading file…</p>}
        {(file.isError || recovery.isError || recovery.isPending || accessLost) && (
          <>
            {(file.error || recovery.error || projectReadRefused || hostAccessLost) && (
              <FileError
                error={
                  file.error ||
                  recovery.error ||
                  (hostAccessLost ? hostReadError : projectReadError)
                }
              />
            )}
            <Button
              variant="outline"
              disabled={recovery.isPending || hostAccessLost}
              onClick={retryRead}
            >
              Retry file
            </Button>
          </>
        )}
        {file.data &&
          (!accessLost || projectReadRefused) &&
          (file.data.type !== "link" ? (
            <div
              className={accessLost || recovery.isPending ? "hidden" : "contents"}
              hidden={accessLost || recovery.isPending}
              inert={accessLost || undefined}
            >
              <ProjectDocumentBody
                key={documentKey}
                projectReadError={
                  hostAccessLost ? hostReadError : projectReadRefused ? projectReadError : undefined
                }
                onOpenLink={onOpenLink}
                pendingComment={pendingComment}
                commentActivation={commentActivation}
                onRetryRead={retryRead}
                readRecoveryPending={recovery.isPending}
                readRecoveryRevision={
                  recovery.data || hostRecoveryRevision
                    ? (recovery.data ?? 0) + hostRecoveryRevision
                    : undefined
                }
                projectId={projectId}
                file={file.data}
                level={accessLost || recovery.isPending ? 0 : level}
                onClose={() => void close()}
                onDeleted={onDeleted}
                fullScreen={fullScreen}
                onToggleFullScreen={() => setFullScreen((value) => !value)}
                onReadDenied={revalidateReadDenial}
                registerLeaveGuard={registerLeaveGuard}
                portalContainer={portalContainer}
              />
            </div>
          ) : !accessLost ? (
            <FileBody
              key={fileId}
              projectId={projectId}
              file={file.data}
              level={level}
              onDeleted={onDeleted}
              onReadDenied={file.refetch}
              initialAction={initialAction}
              onClose={onClose}
            />
          ) : null)}
      </DialogContent>
    </Dialog>
  );
}

/** A document uses the shared viewer while its data and permission scope stay project-local. */
function ProjectDocumentBody({
  projectReadError,
  onOpenLink,
  pendingComment,
  commentActivation,
  onRetryRead,
  readRecoveryPending,
  readRecoveryRevision,
  projectId,
  file,
  level,
  onClose,
  onDeleted,
  fullScreen,
  onToggleFullScreen,
  registerLeaveGuard,
  onReadDenied,
  portalContainer,
}: {
  projectReadError?: Error;
  onOpenLink?: (href: string) => boolean;
  pendingComment?: { current: ((targetFileId: string) => boolean) | null };
  commentActivation?: number;
  onRetryRead: () => void;
  readRecoveryPending: boolean;
  readRecoveryRevision?: number;
  portalContainer: HTMLElement | null;
  projectId: string;
  file: ProjectFile;
  level: number;
  onClose: () => void;
  onDeleted: (id: string) => void;
  fullScreen: boolean;
  onToggleFullScreen: () => void;
  onReadDenied: (refusedAt?: number) => void;
  registerLeaveGuard: (guard: () => Promise<"leave" | "cancel">) => () => void;
}) {
  const owner = useWorkspaceDraftOwner();
  const client = useQueryClient();
  const [readRefused, setReadRefused] = useState(false);
  const mime = mimeEssence(file.content_type);
  const text = isProjectTextFile(mime, file.filename);
  // Only explicit preview types select a renderer. Extension fallbacks stay plain text.
  const textExtension: Record<string, string> = {
    "text/markdown": "md",
    "text/x-markdown": "md",
    "text/csv": "csv",
    "text/tab-separated-values": "tsv",
    "application/json": "json",
    "application/xml": "xml",
  };
  const extension =
    mime === "text/plain" && /\.(md|markdown)$/i.test(file.filename)
      ? "md"
      : (textExtension[mime] ?? "txt");
  const renderPath = text ? `${file.id}.${extension}` : file.filename;
  const scope = useMemo(
    () => ({
      projectId,
      portalContainer,
      file,
      renderPath,
      level: readRefused ? 0 : level,
      owner,
      onReadDenied,
      onReadRefusal: setReadRefused,
      readRefusalError: projectReadError,
      onRetryRead,
      readRecoveryPending,
      readRecoveryRevision,
      onOpenLink,
      pendingComment,
      commentActivation,
    }),
    [
      projectId,
      projectReadError,
      file,
      renderPath,
      level,
      owner,
      onReadDenied,
      readRefused,
      portalContainer,
      onRetryRead,
      readRecoveryPending,
      readRecoveryRevision,
      onOpenLink,
      pendingComment,
      commentActivation,
    ],
  );
  const [search] = useSearchParams();
  const { projectName } = useParams<{ projectName: string }>();
  const rebasePath = useRebasePath();
  const [manage, setManage] = useState(false);
  const [folder, setFolder] = useState(file.folder);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const canManage = canEditBoard(level) && !readRefused && !projectReadError;
  useLayoutEffect(() => {
    if (!canManage) {
      setConfirmDelete(false);
    }
  }, [canManage]);
  const deleteButton = useRef<HTMLButtonElement>(null);
  const [moveResult, setMoveResult] = useState<string | null>(null);
  const mutation = useMutation({
    mutationKey: [...factoryKeys.file(projectId, file.id), "write"],
    onMutate: () => setMoveResult(null),
    mutationFn: async (action: "move" | "delete") => {
      if (action === "move")
        return moveProjectFile(projectId, file.id, normalizeFolderPath(folder));
      await deleteProjectFile(projectId, file.id);
      return null;
    },
    onSuccess: (result) => {
      if (result) {
        client.setQueryData(factoryKeys.file(projectId, file.id), result);
        setFolder(result.folder);
        setMoveResult(result.folder ? `Moved to ${result.folder}` : "Moved to root");
      } else {
        saveProjectFileDraft(projectId, file.id, null, owner);
        onDeleted(file.id);
      }
      void refreshProjectFileLists(client, projectId);
      if (file.ticket_id)
        void client.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, file.ticket_id) });
    },
  });
  const link = projectFileViewerUrl(rebasePath, projectName, projectId, file.id);
  if (file.ticket_id) link.searchParams.set("ticket", file.ticket_id);
  const supported =
    text ||
    mime === "application/pdf" ||
    classifyImage(mime).kind === "raster" ||
    !!allowedVideoType(mime, file.filename);
  const previewLimit = allowedVideoType(mime, file.filename)
    ? FACTORY_MEDIA_MAX_BYTES
    : mime === "application/pdf"
      ? PDF_PREVIEW_MAX_BYTES
      : classifyImage(mime).kind === "raster"
        ? IMAGE_PREVIEW_MAX_BYTES
        : TEXT_PREVIEW_MAX_BYTES;
  const fallback = !supported
    ? "Preview unavailable for this file type. Download to open it."
    : file.bytes > previewLimit
      ? "File is too large to preview. Download to open it."
      : null;
  return (
    <FileViewerContext.Provider value={null}>
      <ProjectFileScopeContext.Provider value={scope}>
        <FileViewer
          open
          frameless
          syncUrl={false}
          agentId={null}
          conversationId={projectFileScopeId(projectId, file.id)}
          path={renderPath}
          title={file.title || file.filename}
          labelledActions
          fileLink={link.toString()}
          permissionLevel={level}
          linkedCommentId={search.get("comment") ?? undefined}
          registerLeaveGuard={registerLeaveGuard}
          onOpenInNewTab={() => {
            const next = new URL(link);
            next.searchParams.set("full", "1");
            window.open(next.toString(), "_blank", "noopener");
          }}
          onClose={onClose}
          onCloseTab={onClose}
          pathHeader={
            <div className="flex min-w-0 items-center gap-3">
              <DialogTitle className="truncate !min-h-0 !pr-0 text-sm font-medium">
                {file.title || file.filename}
              </DialogTitle>
              <span className="truncate text-xs text-muted-foreground">
                {[file.folder, file.filename].filter(Boolean).join("/")}
              </span>
            </div>
          }
          projectFallback={fallback ? <p className="p-4">{fallback}</p> : undefined}
          onManageProjectFile={canManage ? () => setManage((open) => !open) : undefined}
          toolbarTrailing={
            <>
              <Button
                size="icon-sm"
                variant="ghost"
                aria-label={fullScreen ? "Exit full screen" : "Full screen"}
                onClick={onToggleFullScreen}
              >
                {fullScreen ? (
                  <Minimize2Icon className="size-4" />
                ) : (
                  <Maximize2Icon className="size-4" />
                )}
              </Button>
              <Button size="icon-sm" variant="ghost" aria-label="Close" onClick={onClose}>
                <XIcon className="size-4" />
              </Button>
            </>
          }
        />
        {manage && canManage && (
          <div className="flex shrink-0 flex-wrap items-center gap-2 border-t p-2">
            <Input
              aria-label="Move to folder"
              value={folder}
              onChange={(e) => setFolder(e.target.value)}
              placeholder="Folder path (empty for root)"
              disabled={mutation.isPending}
            />
            <Button
              disabled={mutation.isPending || normalizeFolderPath(folder) === file.folder}
              onClick={() => mutation.mutate("move")}
            >
              Move
            </Button>
            <Button
              variant="destructive"
              disabled={mutation.isPending}
              ref={deleteButton}
              onClick={() => setConfirmDelete(true)}
            >
              Delete file…
            </Button>
          </div>
        )}
        {moveResult && (
          <p role="status" className="p-2 text-sm text-muted-foreground">
            {moveResult}
          </p>
        )}
        {mutation.error && mutation.variables === "move" && <FileError error={mutation.error} />}
        <Dialog
          open={confirmDelete && canManage}
          onOpenChange={(open) => {
            if (!mutation.isPending) setConfirmDelete(open);
          }}
        >
          <DialogContent
            showCloseButton={!mutation.isPending}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              deleteButton.current?.focus();
            }}
          >
            <DialogHeader>
              <DialogTitle>Permanently delete this file?</DialogTitle>
              <DialogDescription>
                {file.filename} will be permanently deleted. This cannot be undone.
              </DialogDescription>
            </DialogHeader>
            {mutation.error && mutation.variables === "delete" && (
              <FileError error={mutation.error} />
            )}
            <Button disabled={mutation.isPending} onClick={() => setConfirmDelete(false)}>
              Cancel
            </Button>
            <Button
              variant="destructive"
              disabled={mutation.isPending}
              loading={mutation.isPending}
              aria-label="Delete permanently"
              onClick={() => mutation.mutate("delete")}
            >
              Delete permanently
            </Button>
          </DialogContent>
        </Dialog>
      </ProjectFileScopeContext.Provider>
    </FileViewerContext.Provider>
  );
}

/** Copied links and existing entry points share one project-scoped dialog. */
export function ProjectFileViewerHost({
  projectId,
  level,
}: {
  projectId: string | null;
  level: number | null;
}) {
  const client = useQueryClient();
  const owner = useWorkspaceDraftOwner();
  const factoryAvailable = useFactoryFeature();
  const { projectName } = useParams<{ projectName: string }>();
  const rebasePath = useRebasePath();
  const hostAccessLost = !projectId || level === null;
  const [readRefusal, setReadRefusal] = useState<{
    projectId: string;
    owner: string;
    refusal: ProjectReadRefusal;
  } | null>(null);
  useLayoutEffect(() => {
    if (!projectId) return;
    const observe = (query: {
      queryHash: string;
      queryKey: readonly unknown[];
      state: { error: unknown; errorUpdatedAt: number; dataUpdatedAt: number; status: string };
    }) => {
      const [scope, project, resource, item, child] = query.queryKey;
      const files =
        resource === "files" &&
        (item === "list" || item === "folders") &&
        query.queryKey.length === 4;
      const attachments =
        resource === "ticket" && child === "attachments" && query.queryKey.length === 5;
      const error = query.state.error;
      if (scope !== "factory" || project !== projectId || (!files && !attachments)) return;
      if (query.state.status === "success") {
        setReadRefusal((current) =>
          current?.projectId === projectId &&
          current.owner === owner &&
          current.refusal.queryHash === query.queryHash &&
          query.state.dataUpdatedAt > current.refusal.refusedAt
            ? null
            : current,
        );
      } else if (error instanceof Error && fileReadDenied(error)) {
        setReadRefusal({
          projectId,
          owner,
          refusal: { error, queryHash: query.queryHash, refusedAt: query.state.errorUpdatedAt },
        });
      }
    };
    const cache = client.getQueryCache();
    const unsubscribe = cache.subscribe((event) => {
      if (
        event.type === "updated" &&
        (event.action.type === "error" || event.action.type === "success")
      )
        observe(event.query);
    });
    for (const query of cache.getAll()) observe(query);
    return unsubscribe;
  }, [client, projectId, owner]);
  const [search, setSearch] = useSearchParams();
  const id = search.get("artifact");
  const [displayedId, setDisplayedId] = useState(id);
  const authorizedScope = useRef<{
    projectId: string;
    owner: string;
    fileId: string | null;
  } | null>(null);
  if (projectId && level !== null)
    authorizedScope.current = { projectId, owner, fileId: displayedId };
  const retainedProjectId =
    authorizedScope.current?.owner === owner &&
    (!projectId || projectId === authorizedScope.current.projectId) &&
    (!hostAccessLost || authorizedScope.current.fileId === displayedId)
      ? authorizedScope.current.projectId
      : null;
  const displayedIdRef = useRef(displayedId);
  displayedIdRef.current = displayedId;
  const acceptedSearch = useRef(search);
  const closingId = useRef<string | null>(null);
  const opener = useRef<ProjectFileViewerProps | null>(null);
  const navigationGuard = useRef<(() => Promise<boolean>) | null>(null);
  const pendingComment = useRef<((targetFileId: string) => boolean) | null>(null);
  const [commentActivation, setCommentActivation] = useState(0);
  useEffect(() => {
    if (closingId.current !== null) {
      if (id === closingId.current) return;
      closingId.current = null;
    }
    if (id === displayedId) {
      acceptedSearch.current = search;
      return;
    }
    let cancelled = false;
    const nextSearch = search;
    void (async () => {
      const allowed = !navigationGuard.current || (await navigationGuard.current());
      if (cancelled) return;
      if (allowed) {
        if (opener.current?.fileId === displayedId) {
          opener.current.onClose();
          opener.current = null;
        }
        acceptedSearch.current = nextSearch;
        setDisplayedId(id);
      } else setSearch(acceptedSearch.current, { replace: true });
    })();
    return () => {
      cancelled = true;
    };
  }, [id, displayedId, search, setSearch]);
  const close = useCallback(() => {
    closingId.current = displayedId;
    setDisplayedId(null);
    opener.current?.onClose();
    opener.current = null;
  }, [displayedId]);
  useLayoutEffect(() => {
    const closedId = closingId.current;
    if (displayedId !== null || closedId === null) return;
    setSearch(
      (current) => {
        if (current.get("artifact") !== closedId) return current;
        const next = new URLSearchParams(current);
        next.delete("artifact");
        next.delete("comment");
        next.delete("full");
        return next;
      },
      { replace: true },
    );
  }, [displayedId, setSearch]);
  const open = useCallback(
    async (
      fileId: string,
      request: ProjectFileViewerProps | null,
      comment: string | null = null,
    ) => {
      if (
        request &&
        fileId === displayedIdRef.current &&
        request.initialAction === opener.current?.initialAction
      ) {
        opener.current = request;
        return;
      }
      if (navigationGuard.current && !(await navigationGuard.current())) {
        request?.onClose();
        return;
      }
      if (opener.current !== request) opener.current?.onClose();
      opener.current = request;
      if (
        comment &&
        fileId === displayedIdRef.current &&
        acceptedSearch.current.get("comment") === comment
      )
        setCommentActivation((activation) => activation + 1);
      setSearch((current) => {
        const next = new URLSearchParams(current);
        next.set("artifact", fileId);
        next.delete("comment");
        next.delete("full");
        if (comment) next.set("comment", comment);
        return next;
      });
    },
    [setSearch],
  );
  const onOpenLink = useCallback(
    (href: string) => {
      if (!projectId || level === null || href.startsWith("#")) return false;
      let url: URL;
      try {
        url = new URL(href, window.location.href);
      } catch {
        return false;
      }
      const prefix = `/v1/projects/${encodeURIComponent(projectId)}/files/`;
      const pathname = stripBasePath(url.pathname);
      if (url.origin !== window.location.origin) return false;
      const homePrefix = stripBasePath(rebasePath("/projects/"));
      const hosted =
        pathname.startsWith(homePrefix) &&
        /^[^/]+$/.test(pathname.slice(homePrefix.length)) &&
        url.searchParams.get("projectId") === projectId;
      const match = pathname.startsWith(prefix)
        ? /^([^/]+)\/content$/.exec(pathname.slice(prefix.length))
        : null;
      let fileId: string | null;
      try {
        fileId = hosted
          ? url.searchParams.get("artifact")
          : match
            ? decodeURIComponent(match[1])
            : null;
      } catch {
        return false;
      }
      if (!fileId) return false;
      const keepDraft = pendingComment.current?.(fileId);
      const comment = url.searchParams.get("comment");
      if (keepDraft) {
        // Hosted links are already viewer URLs; content links would force a download.
        const viewer = hosted
          ? url
          : projectFileViewerUrl(rebasePath, projectName, projectId, fileId);
        if (hosted) viewer.pathname = withBasePath(url.pathname);
        else if (comment) viewer.searchParams.set("comment", comment);
        window.open(viewer.href, "_blank", "noopener,noreferrer");
      } else void open(fileId, null, comment);
      return true;
    },
    [projectId, projectName, level, open, rebasePath],
  );
  useLayoutEffect(() => {
    if (!projectId || level === null) return;
    const onRequest = (event: Event) => {
      const request = (event as CustomEvent<ProjectFileViewerProps>).detail;
      if (request.projectId !== projectId) return;
      event.preventDefault();
      void open(request.fileId, request);
    };
    const onClick = (event: MouseEvent) => {
      if (!factoryAvailable || !displayedId) return;
      const anchor = (event.target as Element | null)?.closest?.("a[href]");
      if (!anchor) return;
      const surface = anchor.closest("[data-project-document]");
      if (
        surface?.getAttribute("data-project-document") !== projectId ||
        surface.getAttribute("data-project-file") !== displayedId ||
        !isViewerLinkActivation(event, anchor)
      )
        return;
      if (onOpenLink(anchor.getAttribute("href")!)) event.preventDefault();
    };
    window.addEventListener(OPEN_PROJECT_FILE, onRequest);
    document.addEventListener("click", onClick, true);
    return () => {
      window.removeEventListener(OPEN_PROJECT_FILE, onRequest);
      document.removeEventListener("click", onClick, true);
    };
  }, [projectId, level, open, onOpenLink, factoryAvailable, displayedId]);
  if (!factoryAvailable || !retainedProjectId || !displayedId) return null;
  return (
    <ProjectFileDialog
      key={`${owner}:${retainedProjectId}:${displayedId}`}
      projectReadRefusal={
        readRefusal?.projectId === retainedProjectId && readRefusal.owner === owner
          ? readRefusal.refusal
          : undefined
      }
      projectId={retainedProjectId}
      fileId={displayedId}
      level={level ?? 0}
      hostAccessLost={hostAccessLost}
      onOpenLink={onOpenLink}
      pendingComment={pendingComment}
      commentActivation={commentActivation}
      initialAction={opener.current?.fileId === displayedId ? opener.current.initialAction : "view"}
      navigationGuard={navigationGuard}
      onClose={close}
      onDeleted={(deleted) => {
        opener.current?.onDeleted(deleted);
        close();
      }}
    />
  );
}

function FileBody({
  projectId,
  file,
  level,
  onDeleted,
  onReadDenied,
  initialAction,
  onClose,
}: {
  projectId: string;
  file: ProjectFile;
  level: number;
  onDeleted: (fileId: string) => void;
  onReadDenied: () => Promise<unknown>;
  initialAction: ProjectFileAction;
  onClose: () => void;
}) {
  const canEdit = canEditBoard(level);
  const [linkAction, setLinkAction] = useState(initialAction);
  const finishLinkAction = () =>
    ["view", "details"].includes(initialAction) ? setLinkAction("view") : onClose();
  const [folder, setFolder] = useState(file.folder);
  const destination = normalizeFolderPath(folder);
  const client = useQueryClient();
  const change = useMutation({
    mutationKey: [...factoryKeys.file(projectId, file.id), "write"],
    mutationFn: async (edit: { kind: "move" } | { kind: "delete" }) => {
      if (edit.kind === "move") return moveProjectFile(projectId, file.id, destination);
      await deleteProjectFile(projectId, file.id);
      return null;
    },
    onSuccess: (result, edit) => {
      if (edit.kind === "delete") {
        onDeleted(file.id);
        client.removeQueries({ queryKey: factoryKeys.file(projectId, file.id) });
      } else if (result) {
        client.setQueryData(factoryKeys.file(projectId, file.id), result);
        setFolder(result.folder);
      }
      if (edit.kind === "move") finishLinkAction();
      void refreshProjectFileLists(client, projectId);
      if (file.ticket_id)
        void client.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, file.ticket_id) });
    },
    onError: (error) => {
      if (fileReadDenied(error)) void onReadDenied();
    },
  });
  const linkDestination = safeProjectLinkUrl(file.link_url);
  return (
    <div className="grid gap-4">
      {canEdit && (linkAction === "edit" || linkAction === "rename") ? (
        <ProjectLinkForm
          projectId={projectId}
          file={file}
          nameOnly={linkAction === "rename"}
          onDone={finishLinkAction}
          onReadDenied={onReadDenied}
        />
      ) : canEdit && linkAction === "move" ? (
        <form
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault();
            if (!change.isPending) change.mutate({ kind: "move" });
          }}
        >
          <Input
            autoFocus
            aria-label="Move to folder"
            placeholder="Folder path (empty for root)"
            value={folder}
            disabled={change.isPending}
            onChange={(event) => setFolder(event.target.value)}
          />
          <div className="flex justify-end gap-2">
            <Button
              type="button"
              variant="ghost"
              disabled={change.isPending}
              onClick={finishLinkAction}
            >
              Cancel
            </Button>
            <Button type="submit" disabled={change.isPending}>
              {change.isPending ? "Moving…" : "Move"}
            </Button>
          </div>
        </form>
      ) : canEdit && linkAction === "delete" ? (
        <div className="space-y-4">
          <p className="text-sm text-muted-foreground">
            Permanently delete “{file.title || file.filename}”?
          </p>
          <div className="flex justify-end gap-2">
            <Button variant="ghost" disabled={change.isPending} onClick={finishLinkAction}>
              Cancel
            </Button>
            <Button
              variant="destructive"
              disabled={change.isPending}
              onClick={() => change.mutate({ kind: "delete" })}
            >
              Delete permanently
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex items-start gap-2">
          {linkDestination ? (
            <a
              href={linkDestination}
              target="_blank"
              rel="noopener noreferrer"
              className="min-w-0 flex-1 break-all text-sm underline"
            >
              Open link: {linkDestination}
            </a>
          ) : (
            <p role="alert" className="flex-1 text-sm">
              This link cannot be opened safely.
            </p>
          )}
          {canEdit && (
            <>
              <Button size="sm" variant="ghost" onClick={() => setLinkAction("edit")}>
                Edit link
              </Button>
              <ProjectLinkMenu name={file.title || file.filename} onAction={setLinkAction} />
            </>
          )}
        </div>
      )}
      {change.isError && <FileError error={change.error} />}
    </div>
  );
}
