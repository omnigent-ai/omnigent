import { useContext, useEffect, useState } from "react";
import { ImageIcon } from "lucide-react";
import { ZoomableImage } from "@/components/ImageLightbox";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import {
  fetchFileContent,
  fileContentToBlob,
  type FileContentResponse,
} from "@/hooks/useFileContent";
import { pathInWorktree } from "@/hooks/useHostWorktrees";
import { useSessionWorktrees } from "@/hooks/useSessionWorktrees";
import { resolveChatFilePath, useWorkspaceEnvironment } from "@/hooks/useWorkspaceChangedFiles";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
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

/** The one nested worktree's copy of an image, or null when none has it. */
async function readWorktreeCopy(
  conversationId: string,
  candidates: string[],
  signal: AbortSignal,
): Promise<FileContentResponse | null> {
  const results = await Promise.allSettled(
    candidates.map((candidate) =>
      fetchFileContent(conversationId, candidate, signal, { scope: "workspace" }),
    ),
  );
  const found = results.flatMap((result) => (result.status === "fulfilled" ? [result.value] : []));
  // Two copies, or a worktree that couldn't be read, can't say which one the agent meant.
  const unread = results.some(
    (result) => result.status === "rejected" && !isNotFound(result.reason),
  );
  if (found.length > 1 || unread) throw new Error("No single worktree has this image");
  return found[0] ?? null;
}

// The lookup key once a relative image is searched for in the session family's workspaces.
const FAMILY_LOOKUP = "\0family";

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
  const resolved = root ? resolveChatFilePath(path, root, home) : null;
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
    lookupKey: string;
  } | null>(null);
  const [failedKey, setFailedKey] = useState<string | null>(null);
  const [missingKey, setMissingKey] = useState<string | null>(null);
  const [worktreesMissedKey, setWorktreesMissedKey] = useState<string | null>(null);
  const filename = path.split("/").pop() || alt || "Image";
  const loadedHere = loaded?.key === imageKey ? loaded : null;
  // An agent working in a worktree nested in the workspace cites images relative to that
  // worktree, so a relative path the root reports missing is looked up in each nested worktree,
  // then in the session family's workspaces, where a worker may have saved it.
  const missingAtRoot = missingKey === imageKey && resolved?.trusted === false && !loadedHere;
  const searchWorktrees = usesViewerWorkspace && missingAtRoot;
  const hostId = useSessionHostId();
  const familyReads = isFeatureEnabled(useServerInfo(), "family_relative_file_reads");
  const worktrees = useSessionWorktrees(
    searchWorktrees ? conversationId : null,
    hostId,
    searchWorktrees ? root : null,
  );
  const worktreeKey =
    searchWorktrees && root && worktrees.data?.status === "ok"
      ? worktrees.data.worktrees
          .flatMap((worktree) => {
            const nested = pathInWorktree(root, worktree.path);
            return nested ? [`${nested}/${previewPath}`] : [];
          })
          .join("\0")
      : "";
  // A changed worktree list is searched again before the family.
  const searchFamily =
    familyReads &&
    missingAtRoot &&
    (!searchWorktrees ||
      !hostId ||
      worktrees.isError ||
      (worktrees.data !== undefined && !worktreeKey) ||
      worktreesMissedKey === `${imageKey}\0${worktreeKey}`);
  // A loaded image keeps the reads it came from, so a refetched worktree list can't reload it.
  const lookupKey = loadedHere ? loadedHere.lookupKey : searchFamily ? FAMILY_LOOKUP : worktreeKey;

  useEffect(() => {
    if (!conversationId || !previewPath) return;
    const extensionType = rasterImageType(previewPath);
    if (!extensionType) return;
    const controller = new AbortController();
    let objectUrl: string | undefined;
    const request: Promise<FileContentResponse | null> =
      lookupKey === FAMILY_LOOKUP
        ? fetchFileContent(conversationId, previewPath, controller.signal, { scope: "family" })
        : lookupKey
          ? readWorktreeCopy(conversationId, lookupKey.split("\0"), controller.signal)
          : fetchFileContent(conversationId, previewPath, controller.signal, {
              scope: previewScope,
            });
    void request
      .then((data) => {
        if (controller.signal.aborted) return;
        if (!data) {
          setWorktreesMissedKey(`${imageKey}\0${lookupKey}`);
          return;
        }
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
        setLoaded({ key: imageKey, url: objectUrl, blob, signal: controller.signal, lookupKey });
      })
      .catch((error: unknown) => {
        // Missing files, denied reads and offline hosts keep the filename chip; only a
        // confirmed miss at the root goes on to search further.
        if (!controller.signal.aborted && !lookupKey && isNotFound(error)) {
          setMissingKey(imageKey);
        }
      });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [conversationId, previewPath, previewScope, imageKey, lookupKey]);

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
