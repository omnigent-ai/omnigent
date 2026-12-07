import { useState } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { factoryFilesUnsupported, factoryKeys, listTicketAttachments } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_READ } from "@/lib/permissionsApi";
import {
  FilePages,
  ProjectFileRow,
  ProjectFileUpload,
  fileReadDenied,
  type ProjectFileAction,
} from "./ProjectFiles";
import { ProjectLinkCreate } from "./ProjectLinks";
import { ProjectFileViewer } from "./ProjectFileViewer";

export function FactoryTicketAttachments({
  projectId,
  ticketId,
  canEdit,
  level = canEdit ? LEVEL_EDIT : LEVEL_READ,
}: {
  projectId: string;
  ticketId: string;
  canEdit: boolean;
  level?: number;
}) {
  const [fileDialog, setFileDialog] = useState<{ id: string; action: ProjectFileAction } | null>(
    null,
  );
  const openFile = (id: string, action: ProjectFileAction = "view") =>
    setFileDialog({ id, action });
  const attachments = useInfiniteQuery({
    queryKey: factoryKeys.ticketAttachments(projectId, ticketId),
    queryFn: ({ pageParam }) => listTicketAttachments(projectId, ticketId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    retry: false,
  });
  const accessLost = fileReadDenied(attachments.error);
  const entries = accessLost
    ? []
    : (attachments.data?.pages.flatMap((page) => page.data) ?? []).filter(
        (entry) => entry.file !== null || !!entry.output.file_id,
      );
  if (factoryFilesUnsupported(attachments.error)) return null;
  return (
    <section aria-label="Attachments" className="flex flex-col gap-3">
      <h3 className="text-sm font-medium text-muted-foreground">Attachments</h3>
      {entries.length > 0 && (
        <ul className="divide-y rounded-lg border">
          {entries.map((entry) =>
            entry.file ? (
              <ProjectFileRow
                key={entry.event_id}
                file={entry.file}
                onOpen={openFile}
                canEdit={canEdit}
                showTicketLink={false}
              />
            ) : (
              <li key={entry.event_id} className="p-3 text-sm text-muted-foreground">
                {entry.output.title || entry.output.filename || "Attachment"} — File no longer
                available
              </li>
            ),
          )}
        </ul>
      )}
      {!attachments.isPending && !attachments.isError && entries.length === 0 && (
        <p className="text-sm text-muted-foreground">No attachments loaded.</p>
      )}
      <FilePages query={attachments} label="attachments" />
      {canEdit && !accessLost && (
        <div className="flex flex-wrap gap-2">
          <ProjectFileUpload projectId={projectId} ticketId={ticketId} />
          <ProjectLinkCreate projectId={projectId} ticketId={ticketId} />
        </div>
      )}
      {fileDialog && !accessLost && (
        <ProjectFileViewer
          key={fileDialog.id}
          projectId={projectId}
          fileId={fileDialog.id}
          initialAction={fileDialog.action}
          level={level}
          onClose={() => setFileDialog((current) => (current === fileDialog ? null : current))}
          onDeleted={(deletedId) =>
            setFileDialog((current) => (current?.id === deletedId ? null : current))
          }
        />
      )}
    </section>
  );
}
