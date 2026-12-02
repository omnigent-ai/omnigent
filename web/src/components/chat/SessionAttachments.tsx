import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FileTextIcon } from "lucide-react";

import { formatFileSize } from "@/components/ComposerAttachments";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { listSessionFiles, type UploadedFile } from "@/lib/filesApi";
import { formatMessageTimestamp } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";
import { removeSessionFile } from "@/store/chatStore";

const TITLE = "Session attachments";
const DESCRIPTION =
  "Archives, documents, and other files the agent opens from disk count toward this " +
  "session’s attachment limit. Removing a file frees room for new ones; messages that " +
  "include it can no longer open it.";

function sessionFilesKey(sessionId: string) {
  return ["session-files", sessionId] as const;
}

/** The files a session stores, each with a Remove action; `listClassName` bounds the list's height. */
function SessionAttachmentsList({
  sessionId,
  listClassName,
}: {
  sessionId: string;
  listClassName: string;
}) {
  const queryClient = useQueryClient();
  const files = useQuery({
    queryKey: sessionFilesKey(sessionId),
    queryFn: () => listSessionFiles(sessionId),
    refetchOnMount: "always",
    retry: false,
  });
  const remove = useMutation({
    mutationFn: (file: UploadedFile) => removeSessionFile(sessionId, file.id),
    onSuccess: (_result, file) => {
      queryClient.setQueryData<UploadedFile[]>(sessionFilesKey(sessionId), (current) =>
        current?.filter((stored) => stored.id !== file.id),
      );
      void queryClient.invalidateQueries({ queryKey: sessionFilesKey(sessionId) });
    },
  });

  return (
    <>
      {files.isPending ? (
        <p role="status" className="text-ui text-muted-foreground">
          Loading attachments…
        </p>
      ) : files.isError ? (
        <div role="alert" className="flex items-center gap-2 text-ui text-destructive">
          <span className="flex-1">Couldn’t load attachments: {files.error.message}</span>
          <Button variant="outline" size="sm" onClick={() => void files.refetch()}>
            Retry
          </Button>
        </div>
      ) : files.data.length === 0 ? (
        <p className="text-ui text-muted-foreground">This session has no stored attachments.</p>
      ) : (
        <ul
          aria-label="Stored attachments"
          className={cn("-mx-1 flex flex-col overflow-y-auto", listClassName)}
        >
          {files.data.map((file) => (
            <li key={file.id} className="flex min-w-0 items-center gap-2 rounded-md px-1 py-1.5">
              <FileTextIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
              <div className="flex min-w-0 flex-1 flex-col">
                <span className="truncate text-ui" title={file.filename}>
                  {file.filename}
                </span>
                <span className="text-xs text-muted-foreground tabular-nums">
                  {formatFileSize(file.bytes)}
                  {file.created_at > 0 && ` · ${formatMessageTimestamp(file.created_at)}`}
                </span>
              </div>
              <Button
                variant="ghost"
                size="sm"
                className="mobile-touch-target text-destructive"
                aria-label={`Remove ${file.filename}`}
                disabled={remove.isPending}
                loading={remove.isPending && remove.variables?.id === file.id}
                onClick={() => remove.mutate(file)}
              >
                Remove
              </Button>
            </li>
          ))}
        </ul>
      )}
      {remove.isError && (
        <p role="alert" className="text-ui text-destructive">
          Couldn’t remove {remove.variables?.filename}: {remove.error.message}
        </p>
      )}
    </>
  );
}

/** The session's stored attachments in a dialog. */
export function SessionAttachmentsDialog({
  sessionId,
  onClose,
}: {
  sessionId: string;
  onClose: () => void;
}) {
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{TITLE}</DialogTitle>
          <DialogDescription>{DESCRIPTION}</DialogDescription>
        </DialogHeader>
        <SessionAttachmentsList sessionId={sessionId} listClassName="max-h-80" />
      </DialogContent>
    </Dialog>
  );
}

/** The session's stored attachments inline, e.g. on a failed upload's card. */
export function SessionAttachmentsPanel({ sessionId }: { sessionId: string }) {
  return (
    <section aria-label={TITLE} className="flex flex-col gap-1.5 border-t border-border pt-1.5">
      <p className="text-xs">{DESCRIPTION}</p>
      {/* Short enough that the card's Retry stays on screen beside the list. */}
      <SessionAttachmentsList sessionId={sessionId} listClassName="max-h-48" />
    </section>
  );
}
