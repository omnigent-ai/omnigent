import { useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { useIsMutating, useMutation, useQueryClient } from "@tanstack/react-query";
import { ChevronDownIcon, MessageCirclePlusIcon, PlusIcon } from "lucide-react";
import { Button, buttonVariants } from "@/components/ui/button";
import { ButtonGroup } from "@/components/ui/button-group";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { createTicket, factoryKeys, writeErrorMessage } from "@/lib/factoryApi";
import { useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { submitOnCommandEnter } from "./factoryFormKeys";
import {
  clearSentFactoryDrafts,
  factoryDraftSender,
  useFactoryDraft,
  type FactoryDraftSender,
} from "./factoryTicketDrafts";
import { PROJECT_PANEL_CHAT_PARAM, PROJECT_PANEL_TICKET_PARAM } from "./projectHomeNavigation";

/** Owns a New ticket draft and write while triggers beneath it can come and go. */
export function FactoryNewTicketDialog({
  projectId,
  children,
}: {
  projectId: string;
  children: ReactNode;
}) {
  const formId = useId();
  const [open, setOpen] = useState(false);
  const [title, setTitle] = useFactoryDraft(projectId, null, "title");
  const [description, setDescription] = useFactoryDraft(projectId, null, "description");
  const mutationKey = [...factoryKeys.board(projectId), "create"];
  const creating = useIsMutating({ mutationKey }) > 0;
  const queryClient = useQueryClient();
  const [searchParams] = useSearchParams();
  const replaceSearchParams = useReplaceSearchParams();
  const file = useMutation({
    mutationKey,
    mutationFn: (submitted: { title: string; description: string; sender: FactoryDraftSender }) =>
      createTicket(projectId, {
        title: submitted.title.trim(),
        description: submitted.description,
      }),
    onSuccess: (_ticket, { sender, ...sent }) => {
      void queryClient.invalidateQueries({ queryKey: factoryKeys.board(projectId) });
      // A draft edited while the ticket was filed, here or in a form opened since, stays whole.
      clearSentFactoryDrafts(projectId, null, sent, sender);
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!title.trim() || queryClient.isMutating({ mutationKey }) > 0) return;
    file.mutate(
      { title, description, sender: factoryDraftSender() },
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
      {children}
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
            onChange={(event) => setTitle(event.target.value)}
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
            onChange={(event) => setDescription(event.target.value)}
            onKeyDown={submitOnCommandEnter}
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

/** Opens the enclosing New ticket dialog without owning its draft. */
export function FactoryNewTicketTrigger({
  appearance = "primary",
  compact = false,
}: {
  appearance?: "primary" | "lane";
  compact?: boolean;
}) {
  return (
    <DialogTrigger asChild>
      <Button
        variant={appearance === "lane" ? "ghost" : "default"}
        size={compact ? "icon" : appearance === "lane" ? "sm" : "default"}
        className={cn(
          appearance === "lane" && "justify-start text-muted-foreground",
          compact && "justify-center",
        )}
      >
        <PlusIcon /> <span className={compact ? "sr-only" : undefined}>New ticket</span>
      </Button>
    </DialogTrigger>
  );
}

export function FactoryProjectActions({
  projectId,
  onNewSession,
  compact = false,
}: {
  projectId: string;
  onNewSession?: () => void;
  compact?: boolean;
}) {
  const openingSession = useRef(false);
  return (
    <FactoryNewTicketDialog projectId={projectId}>
      <DropdownMenu>
        <ButtonGroup aria-label="Create in this project">
          <FactoryNewTicketTrigger compact={compact} />
          {onNewSession && (
            <DropdownMenuTrigger asChild>
              <Button
                size="icon"
                aria-label="More create options"
                className={cn(
                  "border-l! border-primary-cta-foreground/25!",
                  compact ? "w-10" : "w-8",
                )}
              >
                <ChevronDownIcon />
              </Button>
            </DropdownMenuTrigger>
          )}
        </ButtonGroup>
        {onNewSession && (
          <DropdownMenuContent
            align="end"
            className="min-w-0 rounded-lg border-0! bg-transparent! p-0 shadow-none"
            onCloseAutoFocus={(event) => {
              if (openingSession.current) {
                event.preventDefault();
                openingSession.current = false;
                onNewSession();
              }
            }}
          >
            <DropdownMenuItem
              className={cn(
                buttonVariants(),
                "w-full justify-start text-primary-cta-foreground hover:bg-primary-cta/80 focus:bg-primary-cta/80 focus:text-primary-cta-foreground dark:focus:bg-primary-cta/80 [&_svg]:text-current",
              )}
              onSelect={() => {
                openingSession.current = true;
              }}
            >
              <MessageCirclePlusIcon /> New session
            </DropdownMenuItem>
          </DropdownMenuContent>
        )}
      </DropdownMenu>
    </FactoryNewTicketDialog>
  );
}
