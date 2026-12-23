import { createContext, useContext, useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  getProjectFile,
  readProjectFileContent,
  type ProjectFile,
} from "@/lib/factoryApi";
import { loadImageSource } from "@/lib/imageSource";
import { allowedVideoType } from "@/lib/videoFetch";
import { FACTORY_MEDIA_MAX_BYTES } from "./factoryTicketMediaFormat";
import { FactoryTicketFileLink } from "./FactoryTicketFileLink";
import { BoardOnlyContext } from "./useFactoryProject";

export const ActivityMediaOpensViewer = createContext(false);

/** Metadata and bytes both pass the normal authenticated Factory file routes. */
export function FactoryTicketMedia({
  projectId,
  fileId,
  alt,
}: {
  projectId: string;
  fileId: string;
  alt: string;
}) {
  const opensViewer = useContext(ActivityMediaOpensViewer);
  const boardOnly = useContext(BoardOnlyContext);
  const file = useQuery({
    enabled: !boardOnly,
    queryKey: factoryKeys.file(projectId, fileId),
    queryFn: () => getProjectFile(projectId, fileId),
    retry: false,
    gcTime: 0,
  });
  if (boardOnly || file.isError)
    return <span className="text-sm text-muted-foreground">Attachment unavailable: {alt}</span>;
  if (!file.data)
    return (
      <span role="status" className="text-sm text-muted-foreground">
        Loading {alt}…
      </span>
    );
  return (
    <MediaBytes
      key={file.data.id}
      file={file.data}
      alt={alt}
      viewerProjectId={opensViewer ? projectId : undefined}
    />
  );
}
function MediaBytes({
  file,
  alt,
  viewerProjectId,
}: {
  file: ProjectFile;
  alt: string;
  viewerProjectId?: string;
}) {
  const [source, setSource] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const videoType = allowedVideoType(file.content_type, file.filename);
  useEffect(() => {
    const controller = new AbortController();
    let objectUrl: string | null = null;
    setSource(null);
    setFailed(false);
    void (async () => {
      try {
        if (file.bytes > FACTORY_MEDIA_MAX_BYTES) throw new Error("Too large");
        const blob = await readProjectFileContent(file.url, controller.signal);
        if (blob.size > FACTORY_MEDIA_MAX_BYTES) throw new Error("Too large");
        objectUrl = videoType
          ? URL.createObjectURL(new Blob([blob], { type: videoType }))
          : (
              await loadImageSource(blob, {
                type: file.content_type,
                path: file.filename,
                signal: controller.signal,
              })
            ).url;
        if (!controller.signal.aborted) setSource(objectUrl);
        else URL.revokeObjectURL(objectUrl);
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    })();
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [file.url, file.content_type, file.filename, file.bytes, videoType, attempt]);
  if (failed)
    return (
      <span className="text-sm text-muted-foreground">
        Couldn’t preview {alt}.{" "}
        <Button type="button" variant="link" size="sm" onClick={() => setAttempt((n) => n + 1)}>
          Retry preview
        </Button>
      </span>
    );
  if (!source)
    return (
      <span role="status" className="text-sm text-muted-foreground">
        Loading {alt}…
      </span>
    );
  if (videoType) {
    return (
      <>
        <video
          src={source}
          controls
          preload="metadata"
          aria-label={alt}
          className="max-h-80 max-w-full rounded-lg border bg-black"
        />
        {viewerProjectId && (
          <FactoryTicketFileLink projectId={viewerProjectId} fileId={file.id}>
            Open {alt}
          </FactoryTicketFileLink>
        )}
      </>
    );
  }
  const image = (
    <img src={source} alt={alt} className="max-h-80 max-w-full rounded-lg border object-contain" />
  );
  return viewerProjectId ? (
    <FactoryTicketFileLink projectId={viewerProjectId} fileId={file.id} imageLabel={alt}>
      {image}
    </FactoryTicketFileLink>
  ) : (
    image
  );
}
