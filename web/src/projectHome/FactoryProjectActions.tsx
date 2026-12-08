import { useId, useState, type FormEvent } from "react";
import { useIsMutating, useMutation, useQueryClient } from "@tanstack/react-query";
import { PlusIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { createTicket, factoryKeys, writeErrorMessage } from "@/lib/factoryApi";
import { useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { PROJECT_PANEL_CHAT_PARAM, PROJECT_PANEL_TICKET_PARAM } from "./projectHomeNavigation";

export function FactoryProjectActions({ projectId }: { projectId: string }) {
  const formId = useId();
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState({ title: "", description: "" });
  const { title, description } = draft;
  const mutationKey = [...factoryKeys.board(projectId), "create"];
  const creating = useIsMutating({ mutationKey }) > 0;
  const queryClient = useQueryClient();
  const [searchParams] = useSearchParams();
  const replaceSearchParams = useReplaceSearchParams();
  const file = useMutation({
    mutationKey,
    mutationFn: (submitted: { title: string; description: string }) =>
      createTicket(projectId, {
        title: submitted.title.trim(),
        description: submitted.description,
      }),
    onSuccess: (_ticket, submitted) => {
      void queryClient.invalidateQueries({ queryKey: factoryKeys.board(projectId) });
      setDraft((current) =>
        current.title === submitted.title && current.description === submitted.description
          ? { title: "", description: "" }
          : current,
      );
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!title.trim() || queryClient.isMutating({ mutationKey }) > 0) return;
    file.mutate(
      { title, description },
      {
        onSuccess: (ticket) => {
          setOpen(false);
          const next = new URLSearchParams(searchParams);
          next.set(PROJECT_PANEL_TICKET_PARAM, ticket.id);
          next.delete(PROJECT_PANEL_CHAT_PARAM);
          replaceSearchParams(next);
        },
      },
    );
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) file.reset();
      }}
    >
      <DialogTrigger asChild>
        <Button>
          <PlusIcon /> New ticket
        </Button>
      </DialogTrigger>
      <DialogContent>
        <form onSubmit={submit} className="flex flex-col gap-3">
          <DialogHeader>
            <DialogTitle>New ticket</DialogTitle>
          </DialogHeader>
          <label className="text-sm font-medium" htmlFor={`${formId}-title`}>
            Title
          </label>
          <Input
            id={`${formId}-title`}
            placeholder="Title"
            value={title}
            maxLength={160}
            onChange={(event) => setDraft((current) => ({ ...current, title: event.target.value }))}
          />
          <label className="text-sm font-medium" htmlFor={`${formId}-description`}>
            Description
          </label>
          <Textarea
            id={`${formId}-description`}
            placeholder="Description"
            value={description}
            maxLength={3000}
            rows={6}
            onChange={(event) =>
              setDraft((current) => ({ ...current, description: event.target.value }))
            }
          />
          {file.isError && (
            <p role="alert" className="text-sm text-destructive">
              {writeErrorMessage(file.error)}
            </p>
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => {
                setOpen(false);
                file.reset();
              }}
            >
              Cancel
            </Button>
            <Button type="submit" disabled={!title.trim() || creating}>
              {creating ? "Creating…" : "Create ticket"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
