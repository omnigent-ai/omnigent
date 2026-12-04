import { useState } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { factoryKeys, listTicketAttachments } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_READ } from "@/lib/permissionsApi";
import { FilePages, ProjectFileList, ProjectFileUpload, fileReadDenied } from "./ProjectFiles";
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
  const [fileId, setFileId] = useState<string | null>(null);
  const attachments = useInfiniteQuery({
    queryKey: [...factoryKeys.ticket(projectId, ticketId), "attachments"],
    queryFn: ({ pageParam }) => listTicketAttachments(projectId, ticketId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    retry: false,
  });
  const accessLost = fileReadDenied(attachments.error);
  const entries = accessLost ? [] : (attachments.data?.pages.flatMap((page) => page.data) ?? []);
  return (
    <section aria-label="Attachments" className="flex flex-col gap-3">
      <h3 className="text-sm font-medium text-muted-foreground">Attachments</h3>
      {entries.map((entry) =>
        entry.file ? (
          <ProjectFileList key={entry.event_id} files={[entry.file]} onOpen={setFileId} />
        ) : (
          <p key={entry.event_id} className="text-sm text-muted-foreground">
            {entry.output.title || entry.output.filename || "Attachment"} — File no longer available
          </p>
        ),
      )}
      {!attachments.isPending && !attachments.isError && entries.length === 0 && (
        <p className="text-sm text-muted-foreground">No attachments loaded.</p>
      )}
      <FilePages query={attachments} label="attachments" />
      {canEdit && !accessLost && <ProjectFileUpload projectId={projectId} ticketId={ticketId} />}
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
