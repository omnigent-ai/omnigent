import { useContext, useEffect, useState } from "react";
import { ImageIcon } from "lucide-react";
import { ZoomableImage } from "@/components/ImageLightbox";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { fetchFileContent, fileContentToBlob } from "@/hooks/useFileContent";
import { pathInWorktree } from "@/hooks/useHostWorktrees";
import { useSessionWorktrees } from "@/hooks/useSessionWorktrees";
import { resolveChatFilePath, useWorkspaceEnvironment } from "@/hooks/useWorkspaceChangedFiles";
import { ApiError } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import {
  useFileViewer,
  useFileViewerConversationId,
  useWorkspacePaths,
} from "@/shell/FileViewerContext";
import { useSessionHostId } from "@/shell/fileCommands/target";

const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
const RASTER_IMAGE_TYPES_BY_EXTENSION = new Map([
  ["png", "image/png"],
  ["jpg", "image/jpeg"],
  ["jpeg", "image/jpeg"],
  ["gif", "image/gif"],
  ["webp", "image/webp"],
  ["avif", "image/avif"],
  ["bmp", "image/bmp"],
]);
const RASTER_IMAGE_TYPES = new Set(RASTER_IMAGE_TYPES_BY_EXTENSION.values());

function rasterImageType(path: string): string | undefined {
  const extension = path.match(/\.([^.]+)$/)?.[1].toLowerCase() ?? "";
  return RASTER_IMAGE_TYPES_BY_EXTENSION.get(extension);
}

function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

/** An assistant's workspace image, fetched with the displayed session's permissions. */
export function WorkspaceMarkdownImage({ path, alt }: { path: string; alt: string }) {
  const scopedId = useContext(ConversationScopeContext);
  const viewerId = useFileViewerConversationId();
  const viewerPaths = useWorkspacePaths();
  const conversationId = scopedId ?? viewerId;
  const usesViewerWorkspace = conversationId === viewerId;
  const environment = useWorkspaceEnvironment(usesViewerWorkspace ? undefined : conversationId);
  const root = usesViewerWorkspace ? viewerPaths.root : (environment.data?.root ?? null);
  const home = usesViewerWorkspace ? viewerPaths.home : (environment.data?.home ?? null);
  const resolved = root ? resolveChatFilePath(path.replace(/^(\.\/)+/, ""), root, home) : null;
  // A path outside the workspace may sit in a nested worker's workspace (e.g. its sibling
  // worktree); the server serves it only from a family session's workspace.
  const previewPath = resolved?.path ?? null;
  const previewScope = previewPath?.startsWith("/") ? "family" : "workspace";
  const openFile = useFileViewer();
  // The viewer opens paths in its own session, so another session's image stays inert.
  const openInViewer =
    openFile && conversationId && usesViewerWorkspace && resolved && rasterImageType(resolved.path)
      ? () => openFile(resolved.path)
      : null;
  const imageKey = `${conversationId ?? ""}\0${root ?? ""}\0${previewPath ?? ""}`;
  const [loaded, setLoaded] = useState<{
    key: string;
    url: string;
    blob: Blob;
    signal: AbortSignal;
    worktreeKey: string;
  } | null>(null);
  const [failedKey, setFailedKey] = useState<string | null>(null);
  const [missingKey, setMissingKey] = useState<string | null>(null);
  const filename = path.split("/").pop() || alt || "Image";
  const loadedHere = loaded?.key === imageKey ? loaded : null;
  // An agent working in a worktree nested in the workspace cites images relative to that
  // worktree, so a relative path the root reports missing is looked up in each nested worktree.
  const searchWorktrees =
    usesViewerWorkspace && missingKey === imageKey && resolved?.trusted === false && !loadedHere;
  const hostId = useSessionHostId();
  const worktrees = useSessionWorktrees(
    searchWorktrees ? conversationId : null,
    hostId,
    searchWorktrees ? root : null,
  );
  // A loaded image keeps the reads it came from, so a refetched worktree list can't reload it.
  const worktreeKey = loadedHere
    ? loadedHere.worktreeKey
    : searchWorktrees && root && worktrees.data?.status === "ok"
      ? worktrees.data.worktrees
          .flatMap((worktree) => {
            const nested = pathInWorktree(root, worktree.path);
            return nested ? [`${nested}/${previewPath}`] : [];
          })
          .join("\0")
      : "";

  useEffect(() => {
    if (!conversationId || !previewPath) return;
    const extensionType = rasterImageType(previewPath);
    if (!extensionType) return;
    const controller = new AbortController();
    let objectUrl: string | undefined;
    const request = worktreeKey
      ? Promise.allSettled(
          worktreeKey.split("\0").map((candidate) =>
            fetchFileContent(conversationId, candidate, controller.signal, {
              scope: "workspace",
            }),
          ),
        ).then((results) => {
          const found = results.flatMap((result) =>
            result.status === "fulfilled" ? [result.value] : [],
          );
          // Two copies, or a worktree that couldn't be read, can't say which one the agent meant.
          const unread = results.some(
            (result) => result.status === "rejected" && !isNotFound(result.reason),
          );
          if (found.length !== 1 || unread) throw new Error("No single worktree has this image");
          return found[0];
        })
      : fetchFileContent(conversationId, previewPath, controller.signal, { scope: previewScope });
    void request
      .then((data) => {
        if (controller.signal.aborted) return;
        const contentType = data.content_type?.split(";")[0].trim().toLowerCase() ?? extensionType;
        if (
          data.truncated ||
          data.bytes > MAX_IMAGE_BYTES ||
          data.content.length > Math.ceil(MAX_IMAGE_BYTES / 3) * 4 ||
          !RASTER_IMAGE_TYPES.has(contentType)
        ) {
          return;
        }
        const blob = fileContentToBlob({ ...data, content_type: contentType });
        if (blob.size > MAX_IMAGE_BYTES) return;
        objectUrl = URL.createObjectURL(blob);
        setFailedKey(null);
        setLoaded({ key: imageKey, url: objectUrl, blob, signal: controller.signal, worktreeKey });
      })
      .catch((error: unknown) => {
        // Missing files, denied reads and offline hosts keep the filename chip; only a
        // confirmed miss at the root goes on to search the worktrees.
        if (!controller.signal.aborted && !worktreeKey && isNotFound(error)) {
          setMissingKey(imageKey);
        }
      });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [conversationId, previewPath, previewScope, imageKey, worktreeKey]);

  if (loaded?.key !== imageKey || loaded.signal.aborted || failedKey === imageKey) {
    const chipClassName =
      "inline-flex max-w-full items-center gap-1.5 rounded-md border border-border bg-muted px-2 py-1.5 align-middle text-sm text-muted-foreground";
    const chipContent = (
      <>
        <ImageIcon className="size-3.5 shrink-0" aria-hidden="true" />
        <span className="truncate">{filename}</span>
      </>
    );
    if (openInViewer) {
      return (
        <button
          type="button"
          className={cn(
            chipClassName,
            "cursor-pointer transition-colors hover:bg-accent hover:text-foreground",
          )}
          title={path}
          aria-label={alt && alt !== filename ? `Open ${alt} (${filename})` : `Open ${filename}`}
          onClick={openInViewer}
        >
          {chipContent}
        </button>
      );
    }
    return (
      <span className={chipClassName} title={path} role="img" aria-label={alt || filename}>
        {chipContent}
      </span>
    );
  }

  return (
    // The margin sits outside the image so the download button hugs its corner.
    <span className="my-2 inline-flex max-w-full">
      <ZoomableImage
        src={loaded.url}
        alt={alt || filename}
        className="max-h-96 max-w-full rounded-md object-contain"
        downloadName={filename}
        downloadBlob={loaded.blob}
        loading="lazy"
        decoding="async"
        onError={() => {
          URL.revokeObjectURL(loaded.url);
          setFailedKey(imageKey);
        }}
      />
    </span>
  );
}
