import { lazy, Suspense, useEffect, useMemo, useState, useSyncExternalStore } from "react";
import {
  useInfiniteQuery,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
  type InfiniteData,
} from "@tanstack/react-query";
import { Trash2Icon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogClose,
  DialogFooter,
  DialogTrigger,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { downloadApiFile } from "@/hooks/useFileContent";
import type { Comment } from "@/hooks/useComments";
import {
  addProjectFileComment,
  canEditBoard,
  deleteProjectFile,
  deleteProjectFileComment,
  factoryKeys,
  getProjectFile,
  listProjectFileComments,
  moveProjectFile,
  readProjectFileContent,
  updateProjectFileComment,
  type ProjectFile,
  type Page,
} from "@/lib/factoryApi";
import { classifyImage, loadImageSource, mimeEssence } from "@/lib/imageSource";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { LEVEL_MANAGE } from "@/lib/permissionsApi";
import { ApiError } from "@/lib/sessionsApi";
import { safeProjectLinkUrl } from "@/lib/projectLinkUrl";
import { decodePdfAnchor, displayAnchorContent } from "@/shell/pdfCommentHelpers";
import type { ActiveSelection } from "@/shell/codeViewerHelpers";
import {
  FileError,
  FilePages,
  ProjectLinkMenu,
  fileReadDenied,
  refreshProjectFileLists,
  type ProjectFileAction,
} from "./ProjectFiles";
import { ProjectLinkForm } from "./ProjectLinks";

import { allowedVideoType } from "@/lib/videoFetch";
import { FACTORY_MEDIA_MAX_BYTES } from "./factoryTicketMediaFormat";

const COMMENT_ANCHOR_MAX_CHARS = 2_000;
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

type FileSelection = Omit<ActiveSelection, "anchor_content"> & { anchor_content: string | null };

const PdfViewer = lazy(() =>
  import("@/shell/PdfViewer").then((module) => ({ default: module.PdfDocumentViewer })),
);
const FileMarkdown = lazy(() =>
  import("./FactoryTicketMarkdown").then((module) => ({ default: module.TicketMarkdown })),
);

export function ProjectFileViewer({
  projectId,
  fileId,
  level,
  onClose,
  onDeleted,
  initialAction = "view",
}: {
  projectId: string;
  fileId: string;
  level: number;
  onClose: () => void;
  onDeleted: (fileId: string) => void;
  initialAction?: ProjectFileAction;
}) {
  const [selectionActionContainer, setSelectionActionContainer] = useState<HTMLDivElement | null>(
    null,
  );
  const file = useQuery({
    queryKey: factoryKeys.file(projectId, fileId),
    queryFn: () => getProjectFile(projectId, fileId),
    retry: false,
  });
  const accessLost = fileReadDenied(file.error);
  const writePending =
    useIsMutating({
      mutationKey: [...factoryKeys.file(projectId, fileId), "write"],
      exact: true,
    }) > 0;
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !writePending) onClose();
      }}
    >
      <DialogContent
        className={
          file.data?.type === "link" || initialAction !== "view"
            ? "flex max-h-[85vh] max-w-[95vw] flex-col overflow-y-auto sm:max-w-md"
            : "flex h-[85vh] max-w-[95vw] flex-col sm:max-w-6xl"
        }
        showCloseButton={!writePending}
      >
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
            {!accessLost && file.data?.type === "link" && ["move", "delete"].includes(initialAction)
              ? file.data.title || file.data.filename
              : !accessLost && file.data?.description
                ? file.data.description
                : file.data?.type === "link"
                  ? "Saved link"
                  : "Project file preview and comments"}
          </DialogDescription>
        </DialogHeader>
        <div
          ref={setSelectionActionContainer}
          data-pdf-comment-actions=""
          className="pointer-events-none absolute inset-0"
        />
        {file.isPending && <p role="status">Loading file…</p>}
        {file.isError && (
          <>
            <FileError error={file.error} />
            <Button variant="outline" onClick={() => void file.refetch()}>
              Retry file
            </Button>
          </>
        )}
        {file.data && !accessLost && (
          <FileBody
            key={fileId}
            projectId={projectId}
            file={file.data}
            level={level}
            selectionActionContainer={selectionActionContainer}
            onDeleted={onDeleted}
            onReadDenied={file.refetch}
            initialAction={initialAction}
            onClose={onClose}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}

function FileBody({
  projectId,
  file,
  level,
  selectionActionContainer,
  onDeleted,
  onReadDenied,
  initialAction,
  onClose,
}: {
  projectId: string;
  file: ProjectFile;
  level: number;
  selectionActionContainer: HTMLElement | null;
  onDeleted: (fileId: string) => void;
  onReadDenied: () => Promise<unknown>;
  initialAction: ProjectFileAction;
  onClose: () => void;
}) {
  const canEdit = canEditBoard(level);
  const isLink = file.type === "link";
  const [linkAction, setLinkAction] = useState(initialAction);
  const finishLinkAction = () =>
    ["view", "details"].includes(initialAction) ? setLinkAction("view") : onClose();
  const [folder, setFolder] = useState(file.folder);
  const destination = normalizeFolderPath(folder);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [moveResult, setMoveResult] = useState<string | null>(null);
  const [selection, setSelection] = useState<FileSelection | null>(null);
  const selectionTooLong = (selection?.anchor_content?.length ?? 0) > COMMENT_ANCHOR_MAX_CHARS;
  const [body, setBody] = useState("");
  const [editingComment, setEditingComment] = useState<string | null>(null);
  const [editedBody, setEditedBody] = useState("");
  const [source, setSource] = useState(false);
  const [postedComments, setPostedComments] = useState<Comment[]>([]);
  const client = useQueryClient();
  const viewerId = useSyncExternalStore(subscribeIdentity, getCurrentUserId);
  const canModifyComment = (comment: Comment) =>
    canEdit &&
    (comment.created_by === null ||
      comment.created_by === undefined ||
      comment.created_by === viewerId);
  const mime = mimeEssence(file.content_type);
  const isPdf = mime === "application/pdf";
  const isImage = classifyImage(mime).kind === "raster";
  const videoType = allowedVideoType(mime, file.filename);
  const isMarkdown =
    mime === "text/markdown" || (mime === "text/plain" && /\.md$/i.test(file.filename));
  const isText =
    (mime.startsWith("text/") && mime !== "text/html") ||
    ["application/json", "application/xml"].includes(mime);
  let previewLimit = TEXT_PREVIEW_MAX_BYTES;
  if (isPdf) previewLimit = PDF_PREVIEW_MAX_BYTES;
  else if (isImage) previewLimit = IMAGE_PREVIEW_MAX_BYTES;
  else if (videoType) previewLimit = FACTORY_MEDIA_MAX_BYTES;
  const supportedPreview = isImage || isPdf || isText || Boolean(videoType);
  const previewable = !isLink && supportedPreview && file.bytes <= previewLimit;
  const content = useQuery({
    queryKey: [...factoryKeys.file(projectId, file.id), "content"],
    queryFn: async ({ signal }) => {
      const blob = await readProjectFileContent(file.url, signal);
      if (videoType && blob.size > FACTORY_MEDIA_MAX_BYTES)
        throw new Error("File is too large to preview. Download to open it.");
      return {
        blob,
        text: isText ? await blob.text() : "",
        pdf: isPdf ? blob : null,
      };
    },
    retry: false,
    gcTime: 0,
    enabled: previewable,
  });
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [imageError, setImageError] = useState<unknown>(null);
  useEffect(() => {
    if ((!isImage && !videoType) || !content.data || content.isError) return;
    const controller = new AbortController();
    setImageUrl(null);
    setImageError(null);
    let objectUrl: string | null = null;
    void (
      videoType
        ? Promise.resolve({
            url: URL.createObjectURL(new Blob([content.data.blob], { type: videoType })),
          })
        : loadImageSource(content.data.blob, { type: mime, signal: controller.signal })
    )
      .then((image) => {
        if (controller.signal.aborted) URL.revokeObjectURL(image.url);
        else {
          objectUrl = image.url;
          setImageUrl(image.url);
        }
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setImageError(error);
      });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [isImage, videoType, mime, content.data, content.isError]);
  const comments = useInfiniteQuery({
    queryKey: [...factoryKeys.file(projectId, file.id), "comments"],
    queryFn: ({ pageParam }) => listProjectFileComments(projectId, file.id, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    retry: false,
    enabled: !isLink,
  });
  useEffect(() => {
    if (fileReadDenied(content.error) || fileReadDenied(comments.error)) void onReadDenied();
  }, [comments.error, content.error, onReadDenied]);
  useEffect(() => {
    const loadedIds = new Set(
      comments.data?.pages.flatMap((page) => page.data.map((comment) => comment.id)),
    );
    setPostedComments((current) => current.filter((comment) => !loadedIds.has(comment.id)));
  }, [comments.data]);
  const change = useMutation({
    mutationKey: [...factoryKeys.file(projectId, file.id), "write"],
    mutationFn: async (edit: { kind: "move" } | { kind: "delete" }) => {
      if (edit.kind === "move") return moveProjectFile(projectId, file.id, destination);
      await deleteProjectFile(projectId, file.id);
      return null;
    },
    onMutate: () => setMoveResult(null),
    onSuccess: (result, edit) => {
      if (edit.kind === "delete") {
        onDeleted(file.id);
        client.removeQueries({ queryKey: factoryKeys.file(projectId, file.id) });
      } else if (result) {
        client.setQueryData(factoryKeys.file(projectId, file.id), result);
        setFolder(result.folder);
        setMoveResult(result.folder ? `Moved to ${result.folder}` : "Moved to root");
      }
      if (isLink && edit.kind === "move") finishLinkAction();
      void refreshProjectFileLists(client, projectId);
      if (file.ticket_id)
        void client.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, file.ticket_id) });
    },
    onError: (error) => {
      if (isLink && fileReadDenied(error)) void onReadDenied();
    },
  });
  const commentWrite = useMutation({
    mutationFn: (
      write:
        | { kind: "add"; body: string; selection: FileSelection | null }
        | { kind: "edit"; comment: Comment; body: string }
        | { kind: "status"; comment: Comment }
        | { kind: "delete"; comment: Comment },
    ) => {
      if (write.kind === "add")
        return addProjectFileComment(projectId, file.id, {
          body: write.body,
          start_index: write.selection?.start_index ?? 0,
          end_index: write.selection?.end_index ?? 0,
          anchor_content: write.selection?.anchor_content ?? null,
        });
      if (write.kind === "delete")
        return deleteProjectFileComment(projectId, file.id, write.comment.id).then(() => null);
      if (write.kind === "edit")
        return updateProjectFileComment(projectId, file.id, write.comment.id, { body: write.body });
      return updateProjectFileComment(projectId, file.id, write.comment.id, {
        status: write.comment.status === "draft" ? "addressed" : "draft",
      });
    },
    onSuccess: (result, write) => {
      const key = [...factoryKeys.file(projectId, file.id), "comments"];
      if (write.kind === "delete") {
        setPostedComments((current) =>
          current.filter((comment) => comment.id !== write.comment.id),
        );
      } else if (result) {
        setPostedComments((current) =>
          write.kind === "add"
            ? [...current.filter((comment) => comment.id !== result.id), result]
            : current.map((comment) => (comment.id === result.id ? result : comment)),
        );
      }
      client.setQueryData<InfiniteData<Page<Comment>>>(key, (current) =>
        current
          ? {
              ...current,
              pages: current.pages.map((page) => ({
                ...page,
                data:
                  write.kind === "delete"
                    ? page.data.filter((comment) => comment.id !== write.comment.id)
                    : page.data.map((comment) =>
                        result && comment.id === result.id ? result : comment,
                      ),
              })),
            }
          : current,
      );
      if (write.kind === "add") {
        setBody((current) => (current === write.body ? "" : current));
        setSelection((current) => (current === write.selection ? null : current));
      }
      if (write.kind === "edit" && editedBody === write.body) setEditingComment(null);
      void client.invalidateQueries({ queryKey: key });
    },
  });
  const download = useMutation({
    mutationFn: () => downloadApiFile(file.url, file.filename),
    onError: (error) => {
      if (fileReadDenied(error)) void onReadDenied();
    },
  });
  const entries = [
    ...new Map(
      [...postedComments, ...(comments.data?.pages.flatMap((page) => page.data) ?? [])].map(
        (comment) => [comment.id, comment],
      ),
    ).values(),
  ].sort((left, right) => left.created_at - right.created_at || left.id.localeCompare(right.id));
  const lostAccess = [content.error, comments.error].some(
    (error) => error instanceof ApiError && [401, 403].includes(error.status),
  );
  // A redacted PDF anchor may retain offsets but no longer contain valid geometry.
  const pdfComments = entries.filter((comment) => decodePdfAnchor(comment.anchor_content) !== null);
  const pdfSelection = useMemo(
    () =>
      selection && decodePdfAnchor(selection.anchor_content)
        ? (selection as ActiveSelection)
        : null,
    [selection],
  );
  const renderPreview = () => {
    if (!previewable)
      return (
        <p>
          {supportedPreview
            ? "File is too large to preview. Download to open it."
            : "Preview unavailable for this file type. Download to open it."}
        </p>
      );
    if (content.isPending) return <p role="status">Loading preview…</p>;
    if (content.isError)
      return (
        <>
          <FileError error={content.error} />
          <Button variant="outline" onClick={() => void content.refetch()}>
            Retry preview
          </Button>
        </>
      );
    if (lostAccess || !content.data) return null;
    if (videoType)
      return imageUrl ? (
        <video
          src={imageUrl}
          controls
          preload="metadata"
          aria-label={file.title || file.filename}
          className="max-h-full max-w-full"
        />
      ) : null;
    if (isImage)
      return imageUrl ? (
        <img src={imageUrl} alt={file.title || file.filename} className="max-w-full" />
      ) : null;
    if (isPdf && content.data.pdf)
      return (
        <Suspense fallback={<p>Loading PDF…</p>}>
          <PdfViewer
            data={content.data.pdf}
            selectionActionContainer={selectionActionContainer}
            canComment={canEdit}
            comments={pdfComments}
            activeSelection={pdfSelection}
            onSetActiveSelection={canEdit ? setSelection : undefined}
          />
        </Suspense>
      );
    if (isMarkdown && !source)
      return (
        <Suspense fallback={<p>Loading Markdown…</p>}>
          <FileMarkdown>{content.data.text}</FileMarkdown>
        </Suspense>
      );
    return (
      <pre
        className="whitespace-pre-wrap break-words text-sm"
        onMouseUp={(event) => {
          if (!canEdit) return;
          const selected = window.getSelection();
          if (!selected?.rangeCount || selected.isCollapsed) return;
          const range = selected.getRangeAt(0);
          if (
            !event.currentTarget.contains(range.startContainer) ||
            !event.currentTarget.contains(range.endContainer)
          )
            return;
          const before = range.cloneRange();
          before.selectNodeContents(event.currentTarget);
          before.setEnd(range.startContainer, range.startOffset);
          const start = before.toString().length;
          setSelection({
            start_index: start,
            end_index: start + range.toString().length,
            anchor_content: range.toString(),
          });
        }}
      >
        {content.data.text}
      </pre>
    );
  };
  if (isLink) {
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
  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        {!isLink && (
          <Button
            size="sm"
            variant="outline"
            disabled={download.isPending || lostAccess}
            onClick={() => download.mutate()}
          >
            Download
          </Button>
        )}
        {isMarkdown && (
          <Button size="sm" variant="outline" onClick={() => setSource((current) => !current)}>
            {source ? "Preview Markdown" : "Show source"}
          </Button>
        )}
        {canEdit && !lostAccess && (
          <>
            <Input
              aria-label="Move to folder"
              value={folder}
              onChange={(event) => {
                setFolder(event.target.value);
                setMoveResult(null);
              }}
              disabled={change.isPending}
              placeholder="Folder path (empty for root)"
              className="max-w-xs"
            />
            <Button
              size="sm"
              variant="outline"
              disabled={change.isPending || destination === file.folder}
              onClick={() => {
                if (destination !== file.folder) change.mutate({ kind: "move" });
              }}
            >
              Move
            </Button>
            <Dialog
              open={confirmDelete}
              onOpenChange={(open) => {
                if (open || !change.isPending) setConfirmDelete(open);
              }}
            >
              <DialogTrigger asChild>
                <Button size="sm" variant="destructive" disabled={change.isPending}>
                  <Trash2Icon /> Delete file…
                </Button>
              </DialogTrigger>
              <DialogContent showCloseButton={!change.isPending}>
                <DialogHeader>
                  <DialogTitle>Permanently delete this file?</DialogTitle>
                  <DialogDescription>
                    {file.filename} will be permanently deleted. This cannot be undone.
                  </DialogDescription>
                </DialogHeader>
                {change.isError && change.variables?.kind === "delete" && (
                  <FileError error={change.error} />
                )}
                <DialogFooter>
                  <DialogClose asChild>
                    <Button variant="outline" disabled={change.isPending}>
                      Cancel
                    </Button>
                  </DialogClose>
                  <Button
                    variant="destructive"
                    aria-label="Delete permanently"
                    loading={change.isPending}
                    onClick={() => change.mutate({ kind: "delete" })}
                  >
                    Delete permanently
                  </Button>
                </DialogFooter>
              </DialogContent>
            </Dialog>
          </>
        )}
      </div>
      {moveResult && (
        <p role="status" className="text-sm text-muted-foreground">
          {moveResult}
        </p>
      )}
      {change.isError && change.variables?.kind === "move" && <FileError error={change.error} />}
      {download.isError && <FileError error={download.error} />}
      {imageError !== null && <FileError error={imageError} />}
      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto md:flex-row">
        <section
          aria-label="File preview"
          className="min-h-48 min-w-0 flex-1 overflow-auto rounded-lg border p-3"
        >
          {renderPreview()}
        </section>
        {!isLink && (
          <section aria-label="File comments" className="flex flex-col gap-3 md:w-80 md:shrink-0">
            <h3 className="text-sm font-medium">Comments</h3>
            {!lostAccess &&
              entries.map((comment) => (
                <article key={comment.id} className="space-y-2 rounded-lg border p-3 text-sm">
                  <p className="text-xs text-muted-foreground">
                    {comment.created_by || "Unknown author"} ·{" "}
                    {comment.status === "addressed" ? "Resolved" : "Open"}
                  </p>
                  {comment.anchor_content && (
                    <blockquote className="break-words text-xs text-muted-foreground">
                      {displayAnchorContent(comment.anchor_content)}
                    </blockquote>
                  )}
                  {canEdit && editingComment === comment.id ? (
                    <form
                      className="space-y-2"
                      onSubmit={(event) => {
                        event.preventDefault();
                        if (editedBody.trim())
                          commentWrite.mutate({ kind: "edit", comment, body: editedBody });
                      }}
                    >
                      <Textarea
                        aria-label="Edit file comment"
                        maxLength={2000}
                        value={editedBody}
                        onChange={(event) => setEditedBody(event.target.value)}
                      />
                      <Button
                        type="submit"
                        size="sm"
                        disabled={!editedBody.trim() || commentWrite.isPending}
                      >
                        Save comment
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={commentWrite.isPending}
                        onClick={() => setEditingComment(null)}
                      >
                        Cancel edit
                      </Button>
                    </form>
                  ) : (
                    <p className="whitespace-pre-wrap break-words">{comment.body}</p>
                  )}
                  {canEdit && (
                    <div className="flex flex-wrap gap-2">
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={commentWrite.isPending}
                        onClick={() => commentWrite.mutate({ kind: "status", comment })}
                      >
                        {comment.status === "draft" ? "Resolve" : "Reopen"}
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() =>
                          setSelection({
                            start_index: comment.start_index,
                            end_index: comment.end_index,
                            anchor_content: comment.anchor_content,
                          })
                        }
                      >
                        Reply
                      </Button>
                      {canModifyComment(comment) && (
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={commentWrite.isPending}
                          onClick={() => {
                            setEditingComment(comment.id);
                            setEditedBody(comment.body);
                          }}
                        >
                          Edit comment
                        </Button>
                      )}
                      {(level >= LEVEL_MANAGE || canModifyComment(comment)) && (
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={commentWrite.isPending}
                          onClick={() => commentWrite.mutate({ kind: "delete", comment })}
                        >
                          Delete comment
                        </Button>
                      )}
                    </div>
                  )}
                </article>
              ))}
            <FilePages query={comments} label="comments" />
            {canEdit && !lostAccess && (
              <form
                className="space-y-2"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (body.trim() && !selectionTooLong)
                    commentWrite.mutate({ kind: "add", body, selection });
                }}
              >
                {selection &&
                  (selection.start_index !== 0 ||
                    selection.end_index !== 0 ||
                    selection.anchor_content) && (
                    <div className="text-xs">
                      Comment on selected range ({selection.start_index}–{selection.end_index}){" "}
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        onClick={() => setSelection(null)}
                      >
                        Clear selection
                      </Button>
                    </div>
                  )}
                {selectionTooLong && (
                  <p role="alert" className="text-sm text-destructive">
                    This selection is too long to quote. Select a smaller range, or clear selection
                    to comment on the whole file.
                  </p>
                )}
                <Textarea
                  aria-label="File comment"
                  placeholder="Add a file comment"
                  maxLength={2000}
                  value={body}
                  onChange={(event) => setBody(event.target.value)}
                />
                <Button
                  type="submit"
                  size="sm"
                  disabled={!body.trim() || selectionTooLong || commentWrite.isPending}
                >
                  Post comment
                </Button>
              </form>
            )}
            {commentWrite.isError && <FileError error={commentWrite.error} />}
          </section>
        )}
      </div>
    </>
  );
}
