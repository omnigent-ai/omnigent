import { useContext, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { useMutation, useMutationState, useQueryClient } from "@tanstack/react-query";
import { PaperclipIcon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { FileDropOverlay } from "@/components/FileDropOverlay";
import { useFileDropTarget } from "@/hooks/useFileDropTarget";
import { clipboardFiles } from "@/lib/attachments";
import { cn } from "@/lib/utils";
import { factoryKeys, uploadProjectFile, writeErrorMessage } from "@/lib/factoryApi";
import { useWorkspaceDraftOwner } from "@/lib/workspaceDraftOwner";
import { subscribeIdentity } from "@/lib/identity";
import {
  factoryDraftRevision,
  factoryDraftSender,
  useFactoryDraftRevision,
} from "./factoryTicketDrafts";
import {
  appendTicketMedia,
  FACTORY_MEDIA_ACCEPT,
  ticketMediaError,
  ticketMediaMarkdown,
  ticketMediaReferences,
  removeTicketMedia,
  isTicketTextType,
} from "./factoryTicketMediaFormat";
import { FactoryTicketFileLink } from "./FactoryTicketFileLink";
import { FactoryTicketMedia } from "./FactoryTicketMedia";
import { BoardOnlyContext } from "./useFactoryProject";
import { refreshProjectFileLists } from "./ProjectFiles";

type UpdateText = (update: (current: string) => string) => void;
interface MediaSelection {
  file: File;
  controller: AbortController;
  sender: ReturnType<typeof factoryDraftSender>;
  revision: number;
  updateText: UpdateText;
  stopSettling?: () => void;
  completed?: string;
  appended?: boolean;
}

/** Pending/failed selections survive panel navigation in the same query client and identity. */
export function useFactoryTicketMedia(
  projectId: string,
  ticketId: string | null,
  field: "description" | "comment",
  updateText: UpdateText,
) {
  const client = useQueryClient();
  const owner = useWorkspaceDraftOwner();
  const revision = useFactoryDraftRevision(projectId, ticketId);
  const mutationKey = [...factoryKeys.board(projectId), "media", ticketId, field];
  const filters = {
    mutationKey,
    exact: true,
    predicate: (mutation: { state: { variables?: unknown } }) => {
      const selection = mutation.state.variables as MediaSelection | undefined;
      return selection?.sender.owner === owner && selection.revision === revision;
    },
  };
  const cache = client.getMutationCache();
  const upload = useMutation({
    mutationKey,
    scope: {
      id:
        cache.findAll(filters)[0]?.options.scope?.id ??
        JSON.stringify([...mutationKey, owner, revision]),
    },
    gcTime: Infinity,
    retry: false,
    mutationFn: (selection: MediaSelection) => {
      selection.controller.signal.throwIfAborted();
      return uploadProjectFile(
        projectId,
        selection.file,
        "",
        undefined,
        selection.controller.signal,
      );
    },
    onSuccess: (file, selection) => {
      selection.completed = ticketMediaMarkdown(
        file.filename,
        file.url,
        isTicketTextType(file.content_type),
      );
      if (
        !selection.controller.signal.aborted &&
        selection.sender.owner === factoryDraftSender().owner
      ) {
        selection.updateText((current) => appendTicketMedia(current, selection.completed!));
        selection.appended = true;
      }
      void refreshProjectFileLists(client, projectId);
      if (ticketId)
        void client.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, ticketId) });
    },
    onSettled: (_data, _error, selection) =>
      queueMicrotask(() => {
        if (selection.appended)
          for (const entry of cache.findAll({ mutationKey, exact: true, status: "success" }))
            if (entry.state.variables === selection) cache.remove(entry);
      }),
  });
  const observedEntries = useMutationState({
    filters,
    select: (mutation) => ({
      mutation,
      selection: mutation.state.variables as MediaSelection,
      file: (mutation.state.variables as MediaSelection).file,
      status: mutation.state.status,
      error: mutation.state.error,
    }),
  });
  const entries = observedEntries.filter(
    (entry) => entry.selection.sender.owner === owner && entry.selection.revision === revision,
  );
  useLayoutEffect(() => {
    for (const entry of entries) {
      const selection = entry.selection;
      if (entry.status !== "success" || !selection.completed || selection.appended) continue;
      if (!selection.controller.signal.aborted)
        updateText((current) => appendTicketMedia(current, selection.completed!));
      selection.appended = true;
      cache.remove(entry.mutation);
    }
  }, [entries, updateText, cache]);
  const outstanding = entries.filter(
    (entry) => entry.status === "pending" || entry.status === "error",
  );
  const [error, setError] = useState<string | null>(null);
  const remove = (entry: (typeof entries)[number]) => {
    entry.selection.controller.abort();
    entry.selection.stopSettling?.();
    client.getMutationCache().remove(entry.mutation);
    void client.getMutationCache().runNext(entry.mutation);
  };
  const attach = (file: File) => {
    const selection: MediaSelection = {
      file,
      controller: new AbortController(),
      sender: factoryDraftSender(),
      revision,
      updateText,
    };
    if (!selection.sender.known)
      // Bind once at initial settlement, even if the panel has closed in the meantime.
      selection.stopSettling = subscribeIdentity(() => {
        const settled = factoryDraftSender();
        if (!settled.known) return;
        if (
          selection.revision === factoryDraftRevision(projectId, ticketId, selection.sender.owner)
        ) {
          selection.sender = settled;
          selection.revision = factoryDraftRevision(projectId, ticketId, settled.owner);
        }
        selection.stopSettling?.();
      });
    upload.mutate(selection);
  };
  return {
    entries: outstanding,
    error,
    remove,
    blocked: outstanding.length > 0,
    pending: outstanding.some((entry) => entry.status === "pending"),
    discard: () => {
      for (const entry of outstanding) if (entry.status === "error") remove(entry);
      setError(null);
    },
    isBlocked: () =>
      client
        .getMutationCache()
        .findAll(filters)
        .some((entry) => ["pending", "error"].includes(entry.state.status)),
    retry: (entry: (typeof entries)[number]) => {
      remove(entry);
      attach(entry.file);
    },
    attach: (files: File[]) => {
      setError(null);
      for (const file of files) {
        const problem = ticketMediaError(file);
        if (problem) setError(problem);
        else attach(file);
      }
    },
  };
}

/** Shared media affordances around the existing creation, description and mention editors. */
export function FactoryTicketMediaEditor({
  projectId,
  text,
  updateText,
  media,
  disabled = false,
  toolbarStart,
  toolbarEnd,
  mediaClassName,
  children,
}: {
  projectId: string;
  text: string;
  updateText: UpdateText;
  media: ReturnType<typeof useFactoryTicketMedia>;
  disabled?: boolean;
  toolbarStart?: ReactNode;
  toolbarEnd?: ReactNode;
  mediaClassName?: string;
  children: ReactNode;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [target, setTarget] = useState<HTMLDivElement | null>(null);
  const boardOnly = useContext(BoardOnlyContext);
  const dragging = useFileDropTarget(
    boardOnly ? null : target,
    (files) => {
      if (!disabled) media.attach(files);
    },
    { exclusive: true },
  );
  if (boardOnly)
    return (
      <>
        {children}
        {toolbarEnd && <div className="ml-auto">{toolbarEnd}</div>}
      </>
    );
  const references = ticketMediaReferences(text, projectId);
  return (
    <div
      ref={setTarget}
      className="relative flex min-w-0 flex-col gap-2"
      onPasteCapture={(event) => {
        if (
          disabled ||
          !(event.target instanceof Node) ||
          !event.currentTarget.contains(event.target)
        )
          return;
        const files = clipboardFiles(event.clipboardData);
        if (files.length) {
          event.preventDefault();
          media.attach(files);
        }
      }}
    >
      {children}
      <div className="flex flex-wrap items-center gap-1">
        <input
          ref={input}
          type="file"
          aria-label="Attach images, videos or text files"
          hidden
          multiple
          accept={FACTORY_MEDIA_ACCEPT}
          disabled={disabled}
          onChange={(event) => {
            media.attach(Array.from(event.target.files ?? []));
            event.target.value = "";
          }}
        />
        {toolbarStart}
        <Button
          type="button"
          variant="ghost"
          size="sm"
          disabled={disabled}
          title="Pick, paste or drop images, videos or text files · up to 50 MB each"
          onClick={() => input.current?.click()}
        >
          <PaperclipIcon aria-hidden /> Attach media
        </Button>
        {toolbarEnd ? (
          <div className="ml-auto">{toolbarEnd}</div>
        ) : (
          <span className="text-xs text-muted-foreground">Paste or drop · up to 50 MB each</span>
        )}
      </div>
      {media.error && (
        <p role="alert" className="text-sm text-destructive">
          {media.error}
        </p>
      )}
      <div className={cn("flex min-w-0 flex-col gap-2 empty:hidden", mediaClassName)}>
        {media.entries.map((entry) => (
          <div
            key={entry.mutation.mutationId}
            className="flex flex-wrap items-center gap-2 rounded-lg border p-2 text-sm"
          >
            <span>
              {entry.file.name} ·{" "}
              {entry.status === "pending" ? "Uploading…" : writeErrorMessage(entry.error)}
            </span>
            {entry.status === "error" && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={disabled}
                onClick={() => media.retry(entry)}
              >
                Retry upload
              </Button>
            )}
            <Button type="button" variant="ghost" size="sm" onClick={() => media.remove(entry)}>
              Remove
            </Button>
          </div>
        ))}
        {references.length > 0 && (
          <div
            aria-label="Attached media"
            className="grid grid-cols-2 gap-3 rounded-xl border bg-muted/20 p-3 [&_img]:max-h-28 [&_video]:max-h-28"
          >
            {references.map((reference, index) => {
              const occurrence = references
                .slice(0, index)
                .filter((item) => item.fileId === reference.fileId).length;
              return (
                <div
                  key={`${reference.fileId}-${occurrence}`}
                  className="flex min-w-0 items-start gap-2"
                >
                  <div className="min-w-0 flex-1">
                    {reference.kind === "file" ? (
                      <FactoryTicketFileLink projectId={projectId} fileId={reference.fileId}>
                        {reference.alt}
                      </FactoryTicketFileLink>
                    ) : (
                      <FactoryTicketMedia
                        projectId={projectId}
                        fileId={reference.fileId}
                        alt={reference.alt}
                      />
                    )}
                  </div>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-sm"
                    disabled={disabled}
                    aria-label={`Remove ${reference.alt}`}
                    onClick={() => {
                      updateText((current) =>
                        removeTicketMedia(current, projectId, reference.fileId, occurrence),
                      );
                    }}
                  >
                    <XIcon aria-hidden />
                  </Button>
                </div>
              );
            })}
          </div>
        )}
      </div>
      {dragging && target && (
        <FileDropOverlay
          container={target}
          label={disabled ? "Upload unavailable" : "Drop images, videos or text files"}
        />
      )}
    </div>
  );
}
