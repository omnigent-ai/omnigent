import { useContext, useId, type ComponentProps, type FormEvent } from "react";
import { useIsMutating, useMutation, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  createTicket,
  factoryKeys,
  writeErrorMessage,
  type FactoryWorkRules,
} from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_READ } from "@/lib/permissionsApi";
import { useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { ticketMediaEditorText, replaceTicketMediaText } from "./factoryTicketMediaFormat";
import { TicketFileLevel } from "./FactoryTicketFileLink";
import { BoardOnlyContext } from "./useFactoryProject";
import { FactoryRuleMenu } from "./FactoryRuleMenu";
import { FactoryTicketLayout } from "./FactoryTicketLayout";
import { FactoryTicketMediaEditor, useFactoryTicketMedia } from "./FactoryTicketMediaEditor";
import {
  clearSentFactoryDrafts,
  factoryDraftSender,
  useFactoryDraft,
  type FactoryDraftSender,
} from "./factoryTicketDrafts";
import { submitOnCommandEnter } from "./factoryFormKeys";
import { PROJECT_PANEL_CHAT_PARAM, PROJECT_PANEL_TICKET_PARAM } from "./projectHomeNavigation";

/** A single creation surface beside the still-mounted board; no ticket is made by attaching media. */
export function FactoryNewTicketPanel({
  level,
  ...props
}: ComponentProps<typeof FactoryNewTicketPanelBody> & { level?: number }) {
  const viewerLevel = level ?? (props.canEdit ? LEVEL_EDIT : LEVEL_READ);
  return (
    <TicketFileLevel.Provider value={viewerLevel}>
      <FactoryNewTicketPanelBody {...props} />
    </TicketFileLevel.Provider>
  );
}

function FactoryNewTicketPanelBody({
  projectId,
  canEdit,
  kinds,
  ...layout
}: {
  projectId: string;
  canEdit: boolean;
  kinds: FactoryWorkRules["kinds"];
  boardHref: string;
  expanded: boolean;
  onExpandedChange: (expanded: boolean) => void;
  onClose: () => void;
}) {
  const formId = useId();
  const boardOnly = useContext(BoardOnlyContext);
  const [title, setTitle] = useFactoryDraft(projectId, null, "title");
  const [description, setDescription] = useFactoryDraft(projectId, null, "description");
  const [kind, setKind] = useFactoryDraft(projectId, null, "kind");
  const unavailable = !!kind && !kinds.some((item) => item.id === kind);
  const media = useFactoryTicketMedia(projectId, null, "description", setDescription);
  const mutationKey = [...factoryKeys.board(projectId), "create"];
  const creating = useIsMutating({ mutationKey }) > 0;
  const client = useQueryClient();
  const [search] = useSearchParams();
  const replace = useReplaceSearchParams();
  const create = useMutation({
    mutationKey,
    mutationFn: (sent: {
      title: string;
      description: string;
      kind: string;
      sender: FactoryDraftSender;
    }) =>
      createTicket(projectId, {
        title: sent.title.trim(),
        description: sent.description,
        ...(sent.kind ? { labels: [{ key: "kind", value: sent.kind }] } : {}),
      }),
    onSuccess: (_ticket, { sender, ...sent }) => {
      void client.invalidateQueries({ queryKey: factoryKeys.board(projectId) });
      clearSentFactoryDrafts(projectId, null, sent, sender);
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (
      !canEdit ||
      unavailable ||
      !title.trim() ||
      description.length > 3000 ||
      media.isBlocked() ||
      client.isMutating({ mutationKey }) > 0
    )
      return;
    create.mutate(
      { title, description, kind, sender: factoryDraftSender() },
      {
        onSuccess: (ticket) => {
          const next = new URLSearchParams(search);
          next.set(PROJECT_PANEL_TICKET_PARAM, ticket.id);
          next.delete(PROJECT_PANEL_CHAT_PARAM);
          replace(next);
        },
      },
    );
  }
  return (
    <FactoryTicketLayout title="New ticket" {...layout}>
      {() =>
        canEdit ? (
          <form onSubmit={submit} className="flex flex-col gap-3">
            <p className="text-sm text-muted-foreground">
              {boardOnly
                ? "Describe the work for your team."
                : "Describe the work and add images or a video to give your team context."}
            </p>
            <label htmlFor={`${formId}-title`} className="text-sm font-medium">
              Title
            </label>
            <Input
              autoFocus
              id={`${formId}-title`}
              placeholder="What needs to be done?"
              value={title}
              maxLength={160}
              onChange={(event) => setTitle(event.target.value)}
              onKeyDown={submitOnCommandEnter}
            />
            {(kinds.length > 0 || unavailable) && (
              <div className="flex flex-col items-start gap-1">
                <span className="text-sm font-medium">Ticket kind (optional)</span>
                <FactoryRuleMenu
                  label="Ticket kind"
                  value={kind}
                  options={Object.fromEntries([
                    ["", "No kind"],
                    ...kinds.map(({ id, name }) => [id, name]),
                  ])}
                  disabled={creating}
                  onChange={setKind}
                />
                {unavailable && (
                  <p role="alert">This kind is unavailable. Choose another or select No kind.</p>
                )}
              </div>
            )}
            <label htmlFor={`${formId}-description`} className="text-sm font-medium">
              Description
            </label>
            <FactoryTicketMediaEditor
              projectId={projectId}
              text={description}
              updateText={setDescription}
              media={media}
              disabled={creating}
            >
              <Textarea
                id={`${formId}-description`}
                placeholder="Describe the work…"
                value={ticketMediaEditorText(description, projectId)}
                maxLength={3000}
                rows={8}
                onChange={(event) => {
                  const value = event.target.value;
                  setDescription((current) => replaceTicketMediaText(current, value, projectId));
                }}
                onKeyDown={submitOnCommandEnter}
              />
            </FactoryTicketMediaEditor>
            {description.length > 3000 && (
              <p role="alert" className="text-sm text-destructive">
                Shorten the description to 3000 characters before creating the ticket.
              </p>
            )}
            {create.isError && (
              <p role="alert" className="text-sm text-destructive">
                {writeErrorMessage(create.error)}
              </p>
            )}
            <div className="flex justify-end gap-2 border-t pt-3">
              <Button type="button" variant="outline" onClick={layout.onClose}>
                Cancel
              </Button>
              <Button
                type="submit"
                disabled={
                  unavailable ||
                  !title.trim() ||
                  creating ||
                  media.blocked ||
                  description.length > 3000
                }
              >
                {creating ? "Creating…" : "Create ticket"}
              </Button>
            </div>
          </form>
        ) : (
          <p className="text-sm text-muted-foreground">
            Editor access is required to create tickets.
          </p>
        )
      }
    </FactoryTicketLayout>
  );
}
