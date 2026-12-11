import { ChevronDownIcon, FolderPlusIcon, LinkIcon } from "lucide-react";
import { useRef, useState, type Ref } from "react";
import { skipToken, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { projectLinkName, safeProjectLinkUrl } from "@/lib/projectLinkUrl";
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
  projectName,
  onCreateFolder,
  triggerRef,
  compact = false,
  disabled = false,
}: {
  projectId: string;
  ticketId?: string;
  folder?: string;
  projectName?: string;
  onCreateFolder?: () => void;
  triggerRef?: Ref<HTMLButtonElement>;
  compact?: boolean;
  disabled?: boolean;
}) {
  const [dialogInstance, setDialogInstance] = useState<object | null>(null);
  const available = useSavedLinksAvailable(projectId);
  const openingFolder = useRef(false);
  return (
    <>
      {onCreateFolder ? (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button ref={triggerRef} size="sm" variant="outline">
              New <ChevronDownIcon className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            align="end"
            onCloseAutoFocus={(event) => {
              if (openingFolder.current) {
                event.preventDefault();
                openingFolder.current = false;
              }
            }}
          >
            <DropdownMenuItem
              onSelect={() => {
                openingFolder.current = true;
                onCreateFolder();
              }}
            >
              <FolderPlusIcon className="size-4" /> Folder…
            </DropdownMenuItem>
            <DropdownMenuItem disabled={!available} onSelect={() => setDialogInstance({})}>
              <LinkIcon className="size-4" /> Link…
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      ) : (
        <Button
          type="button"
          size="sm"
          variant={compact ? "ghost" : "outline"}
          disabled={disabled || !available}
          onClick={() => setDialogInstance({})}
        >
          <LinkIcon className="size-4" /> {compact ? "Attach link" : "Add link"}
        </Button>
      )}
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
          <DialogContent className="sm:max-w-md">
            <DialogHeader>
              <DialogTitle>Add a link</DialogTitle>
              <DialogDescription>
                {ticketId
                  ? "Saved in this ticket’s attachments."
                  : folder
                    ? `Saved in ${folder}.`
                    : `Saved at the top of ${projectName || "this project"}.`}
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
  nameOnly = false,
}: {
  projectId: string;
  ticketId?: string;
  folder?: string;
  file?: ProjectFile;
  onDone: () => void;
  onReadDenied?: () => Promise<unknown>;
  nameOnly?: boolean;
}) {
  const [title, setTitle] = useState(file?.title ?? "");
  const [url, setUrl] = useState(file?.link_url ?? "");
  const description = file?.description ?? "";
  const renameOnly = nameOnly && safeProjectLinkUrl(file?.link_url) !== null;
  const destination = safeProjectLinkUrl((renameOnly ? (file?.link_url ?? "") : url).trim());
  const client = useQueryClient();
  const available = useSavedLinksAvailable(projectId);
  const save = useMutation({
    mutationFn: () => {
      if (!destination) throw new Error("Enter an HTTP or HTTPS URL without credentials.");
      const fields = {
        title: projectLinkName(destination, title),
        link_url: destination,
        description,
      };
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
      className="contents"
      onSubmit={(event) => {
        event.preventDefault();
        event.stopPropagation();
        if (!save.isPending && (file || available)) save.mutate();
      }}
    >
      <div className="space-y-3">
        {!renameOnly && (
          <Input
            aria-label="URL"
            inputMode="url"
            autoComplete="off"
            spellCheck={false}
            autoFocus
            required
            disabled={save.isPending}
            type="url"
            maxLength={2048}
            placeholder="https://…"
            value={url}
            onChange={(event) => setUrl(event.target.value)}
          />
        )}
        <Input
          aria-label="Name"
          autoFocus={renameOnly}
          required={nameOnly}
          disabled={save.isPending}
          maxLength={200}
          placeholder={nameOnly ? "Name" : "Name (optional)"}
          value={title}
          onChange={(event) => setTitle(event.target.value)}
        />
      </div>
      {!file && !available ? (
        <p role="status" className="text-sm text-muted-foreground">
          {UNAVAILABLE_MESSAGE}
        </p>
      ) : (
        save.isError && <FileError error={save.error} />
      )}
      <DialogFooter>
        <Button type="button" variant="ghost" disabled={save.isPending} onClick={onDone}>
          Cancel
        </Button>
        <Button
          type="submit"
          disabled={
            save.isPending || (!file && !available) || !destination || (nameOnly && !title.trim())
          }
        >
          {save.isPending ? "Saving…" : file ? "Save changes" : "Add link"}
        </Button>
      </DialogFooter>
    </form>
  );
}
