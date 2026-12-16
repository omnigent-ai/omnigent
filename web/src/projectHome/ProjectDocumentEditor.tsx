import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { projectFilePreview } from "@/hooks/useFileContent";
import { copyText } from "@/lib/clipboard";
import { factoryKeys, getProjectFile, saveProjectFileContent } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import type { ProjectDocumentSource } from "./projectFileViewerScope";
import { FileError, refreshProjectFileLists } from "./ProjectFiles";

export function ProjectDocumentEditor({
  projectId,
  fileId,
  path,
  initialText,
  revision,
  hasBom,
  lineBreak,
  canEdit,
  onDirtyChange,
  onDone,
}: ProjectDocumentSource & {
  projectId: string;
  fileId: string;
  path: string;
  canEdit: boolean;
  onDirtyChange: (dirty: boolean) => void;
  onDone: () => void;
}) {
  const client = useQueryClient();
  const key = factoryKeys.file(projectId, fileId);
  const [text, setText] = useState(initialText);
  const [conflict, setConflict] = useState(false);
  const update = useMutation({
    mutationKey: [...key, "write"],
    retry: false,
    mutationFn: async (action: "save" | "reload") => {
      const savedText =
        action === "save"
          ? (hasBom ? "\uFEFF" : "") +
            (lineBreak === "\n" ? text : text.replaceAll("\n", lineBreak))
          : undefined;
      const file =
        savedText === undefined
          ? await getProjectFile(projectId, fileId)
          : await saveProjectFileContent(projectId, fileId, revision, savedText);
      const preview = await projectFilePreview(file, path, { savedText });
      return { file, preview };
    },
    onSuccess: async ({ file, preview }) => {
      // An older in-flight read must not roll back either half of the snapshot.
      const contentKey = [...key, "content", "viewer"];
      await Promise.all([
        client.cancelQueries({ queryKey: key, exact: true }),
        client.cancelQueries({ queryKey: contentKey }),
      ]);
      client.setQueryData(key, file);
      client.setQueryData(contentKey, preview);
      void refreshProjectFileLists(client, projectId);
      if (file.ticket_id)
        void client.invalidateQueries({
          queryKey: factoryKeys.ticketAttachments(projectId, file.ticket_id),
        });
      onDone();
    },
    onError: (error, action) => {
      if (action === "save" && error instanceof ApiError && error.status === 409) setConflict(true);
    },
  });

  return (
    <div className="flex h-full flex-col gap-2 p-3">
      <Textarea
        autoFocus
        aria-label="Document text"
        className="min-h-0 flex-1 resize-none font-mono"
        readOnly={!canEdit || update.isPending}
        value={text}
        onChange={(event) => {
          setText(event.target.value);
          onDirtyChange(event.target.value !== initialText);
        }}
      />
      {conflict && (
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <p role="alert">This file changed since you opened it. Reloading discards your edits.</p>
          <Button
            variant="outline"
            onClick={() =>
              void copyText(text).then(
                () => toast.success("Text copied"),
                () => toast.error("Couldn’t copy text. Select and copy it manually."),
              )
            }
          >
            Copy my text
          </Button>
          <Button disabled={update.isPending} onClick={() => update.mutate("reload")}>
            Reload latest
          </Button>
        </div>
      )}
      {update.error && (!conflict || update.variables === "reload") && (
        <FileError error={update.error} />
      )}
      <div className="flex justify-end gap-2">
        <Button variant="outline" disabled={update.isPending} onClick={onDone}>
          Cancel
        </Button>
        <Button
          disabled={!canEdit || conflict || update.isPending || text === initialText}
          onClick={() => update.mutate("save")}
        >
          Save
        </Button>
      </div>
    </div>
  );
}
