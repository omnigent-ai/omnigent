import { LinkIcon } from "lucide-react";
import { useState } from "react";
import { skipToken, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  factoryKeys,
  saveProjectLink,
  updateProjectLink,
  type ProjectFile,
} from "@/lib/factoryApi";
import { FileError, fileReadDenied, refreshProjectFileLists } from "./ProjectFiles";
import { ApiError } from "@/lib/sessionsApi";

const UNAVAILABLE_MESSAGE = "Saved links are not available on this server. Uploads still work.";

function useSavedLinksAvailable(projectId: string): boolean {
  return (
    useQuery<boolean>({
      queryKey: factoryKeys.savedLinksAvailable(projectId),
      queryFn: skipToken,
      initialData: true,
    }).data ?? true
  );
}

export function ProjectLinkCreate({
  projectId,
  ticketId,
  folder = "",
}: {
  projectId: string;
  ticketId?: string;
  folder?: string;
}) {
  const [dialogInstance, setDialogInstance] = useState<object | null>(null);
  const available = useSavedLinksAvailable(projectId);
  return (
    <>
      <Button
        size="sm"
        variant="outline"
        disabled={!available}
        onClick={() => setDialogInstance({})}
      >
        <LinkIcon className="size-4" />
        Save link
      </Button>
      {!available && !dialogInstance && (
        <p role="status" className="text-sm text-muted-foreground">
          {UNAVAILABLE_MESSAGE}
        </p>
      )}
      {dialogInstance && (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open) setDialogInstance(null);
          }}
        >
          <DialogContent>
            <DialogHeader>
              <DialogTitle>Save link</DialogTitle>
              <DialogDescription>
                Keep a link to a document or app. Its contents stay on the original site.
              </DialogDescription>
            </DialogHeader>
            <ProjectLinkForm
              projectId={projectId}
              ticketId={ticketId}
              folder={folder}
              onDone={() =>
                setDialogInstance((current) => (current === dialogInstance ? null : current))
              }
            />
          </DialogContent>
        </Dialog>
      )}
    </>
  );
}

export function ProjectLinkForm({
  projectId,
  ticketId,
  folder,
  file,
  onDone,
  onReadDenied,
}: {
  projectId: string;
  ticketId?: string;
  folder?: string;
  file?: ProjectFile;
  onDone: () => void;
  onReadDenied?: () => Promise<unknown>;
}) {
  const [title, setTitle] = useState(file?.title ?? "");
  const [url, setUrl] = useState(file?.link_url ?? "");
  const [description, setDescription] = useState(file?.description ?? "");
  const client = useQueryClient();
  const available = useSavedLinksAvailable(projectId);
  const save = useMutation({
    mutationFn: () => {
      const fields = { title, link_url: url, description };
      return file
        ? updateProjectLink(projectId, file.id, fields)
        : saveProjectLink(projectId, { ...fields, folder, ticket_id: ticketId });
    },
    onSuccess: (saved) => {
      client.setQueryData(factoryKeys.file(projectId, saved.id), saved);
      void refreshProjectFileLists(client, projectId);
      if (saved.ticket_id)
        void client.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, saved.ticket_id) });
      onDone();
    },
    onError: (error) => {
      if (file && fileReadDenied(error)) void onReadDenied?.();
      if (!file && error instanceof ApiError && [405, 501].includes(error.status)) {
        client.setQueryData(factoryKeys.savedLinksAvailable(projectId), false);
      }
    },
  });
  return (
    <form
      className="flex flex-col gap-3"
      onSubmit={(event) => {
        event.preventDefault();
        if (!save.isPending && (file || available)) save.mutate();
      }}
    >
      <label className="text-sm">
        Title
        <Input
          required
          disabled={save.isPending}
          maxLength={200}
          value={title}
          onChange={(event) => setTitle(event.target.value)}
        />
      </label>
      <label className="text-sm">
        URL
        <Input
          required
          disabled={save.isPending}
          type="url"
          maxLength={2048}
          placeholder="https://example.com/document"
          value={url}
          onChange={(event) => setUrl(event.target.value)}
        />
      </label>
      <label className="text-sm">
        Description (optional)
        <Textarea
          disabled={save.isPending}
          maxLength={2000}
          value={description}
          onChange={(event) => setDescription(event.target.value)}
        />
      </label>
      {!file && !available ? (
        <p role="status" className="text-sm text-muted-foreground">
          {UNAVAILABLE_MESSAGE}
        </p>
      ) : (
        save.isError && <FileError error={save.error} />
      )}
      <div className="flex gap-2">
        <Button
          type="submit"
          size="sm"
          disabled={save.isPending || (!file && !available) || !title.trim() || !url.trim()}
        >
          {save.isPending ? "Saving…" : "Save link"}
        </Button>
        <Button type="button" size="sm" variant="ghost" disabled={save.isPending} onClick={onDone}>
          Cancel
        </Button>
      </div>
    </form>
  );
}
