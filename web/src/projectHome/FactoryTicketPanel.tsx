// A ticket's detail beside the board: its description, open ask, labels, roles and
// sessions, related tickets and activity. Editors edit, move, label and comment;
// everyone else reads.

import { useEffect, useId, useRef, useState, type FormEvent, type RefObject } from "react";
import {
  useIsMutating,
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
  type MutationKey,
} from "@tanstack/react-query";
import { PencilIcon, RotateCcwIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { Textarea } from "@/components/ui/textarea";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useViewerId } from "@/hooks/useViewerId";
import {
  commentOnTicket,
  factoryKeys,
  getTicket,
  updateTicket,
  writeErrorMessage,
  type FactoryStage,
  type Ticket,
  type TicketEdit,
  type ProjectIdentity,
} from "@/lib/factoryApi";
import { activeStages, endStages, isEndStage } from "@/lib/factoryStages";
import { ApiError } from "@/lib/sessionsApi";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import { CopyTicketLinkButton, FactoryRelatedTickets } from "./FactoryRelatedTickets";
import { RoleMentionTextarea } from "./FactoryRoleMentions";
import { StageIcon } from "./FactoryStageAppearance";
import { FactoryTicketActivity } from "./FactoryTicketActivity";
import { FactoryTicketDecision } from "./FactoryTicketDecisionPanel";
import {
  TicketAssigneePicker,
  TicketLabelChips,
  TicketLabelEditor,
} from "./FactoryTicketLabelControls";
import { FactoryTicketLayout } from "./FactoryTicketLayout";
import { TicketMarkdown } from "./FactoryTicketMarkdown";
import { FactoryTicketPullRequests, refreshTicketPullRequests } from "./FactoryTicketPullRequests";
import { FactoryTicketRoles, useFactoryIdentities, useSessionReadable } from "./FactoryTicketRoles";
import { submitOnCommandEnter } from "./factoryFormKeys";
import {
  clearSentFactoryDrafts,
  dropDraftsOnRefusal,
  dropFactoryDrafts,
  factoryDraftSender,
  useFactoryDraft,
  type FactoryDraftSender,
} from "./factoryTicketDrafts";

const NO_RELATED: string[] = [];
const NO_ROLES: ProjectIdentity[] = [];

interface PullRequestAttachmentVariables {
  url: string;
  sender: FactoryDraftSender;
}

interface TicketPanelLayoutProps {
  boardHref: string;
  expanded: boolean;
  onExpandedChange: (expanded: boolean) => void;
  onClose: () => void;
}

export function FactoryTicketPanel({
  projectId,
  ticketId,
  stages,
  canEdit,
  activityPaused = false,
  returnFocusSessionId = null,
  onFocusReturned,
  ...layout
}: {
  projectId: string;
  ticketId: string;
  stages: FactoryStage[];
  canEdit: boolean;
  /** While a chat covers the ticket, its activity unmounts, so nothing marks it read. */
  activityPaused?: boolean;
  /** The role chat just closed, whose card takes focus back. */
  returnFocusSessionId?: string | null;
  onFocusReturned?: () => void;
} & TicketPanelLayoutProps) {
  const client = useQueryClient();
  // Removals arrive through the activity's watch, which pauses under a chat, so the ticket,
  // the pull requests linked meanwhile and their statuses are read again once the chat closes.
  const wasPaused = useRef(activityPaused);
  useEffect(() => {
    if (wasPaused.current && !activityPaused) {
      void client.invalidateQueries({
        queryKey: factoryKeys.ticket(projectId, ticketId),
        exact: true,
      });
      void refreshTicketPullRequests(client, projectId, ticketId);
    }
    wasPaused.current = activityPaused;
  }, [activityPaused, client, projectId, ticketId]);
  const editor = useTicketEditor(projectId, ticketId);
  const viewerId = useViewerId();
  const identities = useFactoryIdentities(projectId);
  const assigneeLabelId = useId();
  const labelWrite = useTicketWrite(projectId, ticketId, (changes: TicketEdit) =>
    updateTicket(projectId, ticketId, changes),
  );
  const assigneeWrite = useTicketWrite(projectId, ticketId, (changes: TicketEdit) =>
    updateTicket(projectId, ticketId, changes),
  );
  const answer = useTicketWrite(projectId, ticketId, (text: string) =>
    commentOnTicket(projectId, ticketId, text),
  );
  const attachKey = [...factoryKeys.ticket(projectId, ticketId), "attach-pull-request"];
  const attachWrite = useTicketWrite(
    projectId,
    ticketId,
    ({ url }: PullRequestAttachmentVariables) =>
      updateTicket(projectId, ticketId, { outputs: [{ type: "pull_request", url }] }),
    {
      mutationKey: attachKey,
      onDone: ({ url, sender }) =>
        clearSentFactoryDrafts(projectId, ticketId, { pullRequestUrl: url }, sender),
    },
  );
  const attaching = useIsMutating({ mutationKey: attachKey }) > 0;
  const attachmentResult = useMutationState({
    filters: { mutationKey: attachKey, exact: true },
    select: (mutation) => ({
      error: mutation.state.status === "error" ? mutation.state.error : undefined,
      variables: mutation.state.variables as PullRequestAttachmentVariables | undefined,
    }),
  }).at(-1);
  async function attachPullRequest(url: string): Promise<boolean> {
    if (!canEdit || client.isMutating({ mutationKey: attachKey }) > 0) return false;
    await attachWrite.mutateAsync({ url, sender: factoryDraftSender() });
    return true;
  }
  // Description file paths open in the Lead's workspace once a read of its session
  // succeeds; a refusal or deletion unbinds them, a transient failure doesn't.
  const leadId = identities.data?.data.find((role) => role.is_lead)?.active_session_id ?? null;
  const leadSessionId = useSessionReadable(leadId) ? leadId : null;
  const {
    formId,
    editing,
    setEditing,
    title,
    setTitle,
    description,
    setDescription,
    edit,
    changeStage,
    writePending,
  } = editor;
  const removalRevision = useRef(0);
  const ticketKey = `${projectId}:${ticketId}`;
  const [removedKey, setRemovedKey] = useState<string | null>(null);
  const unavailable = removedKey === ticketKey;
  useEffect(() => {
    return sessionUpdatesSocket.subscribe((frame) => {
      if (
        frame.type === "ticket_removed" &&
        frame.project_id === projectId &&
        frame.ticket_id === ticketId
      ) {
        removalRevision.current += 1;
        setRemovedKey(`${projectId}:${ticketId}`);
        dropFactoryDrafts(projectId, ticketId);
        setEditing(false);
        setTitle("");
        setDescription("");
        // Details can still be loading before activity subscribes.
        client.removeQueries({ queryKey: factoryKeys.ticket(projectId, ticketId) });
      }
    });
  }, [projectId, ticketId, client, setEditing, setTitle, setDescription]);
  const ticketQuery = useQuery({
    queryKey: factoryKeys.ticket(projectId, ticketId),
    queryFn: async () => {
      // Whoever reads the ticket is whose unsent comment a refusal drops, even after a switch.
      const reader = factoryDraftSender();
      try {
        return await getTicket(projectId, ticketId);
      } catch (error) {
        dropDraftsOnRefusal(error, reader, projectId, ticketId);
        throw error;
      }
    },
    enabled: !unavailable,
  });
  const accessLost =
    ticketQuery.error instanceof ApiError && [401, 403, 404].includes(ticketQuery.error.status);
  const commentBox = useRef<HTMLTextAreaElement>(null);
  const ticket = unavailable || accessLost ? undefined : ticketQuery.data;
  if (!ticket) {
    return (
      <FactoryTicketLayout title="Ticket" {...layout}>
        {() =>
          ticketQuery.isError || unavailable ? (
            <div role="alert" className="flex flex-col items-start gap-2 text-sm">
              <span className="text-muted-foreground">Couldn’t load this ticket.</span>
              <Button
                variant="outline"
                size="sm"
                onClick={() => {
                  const revision = removalRevision.current;
                  void ticketQuery.refetch().then((result) => {
                    if (result.isSuccess && removalRevision.current === revision)
                      setRemovedKey((current) => (current === ticketKey ? null : current));
                  });
                }}
              >
                Try again
              </Button>
            </div>
          ) : (
            <Spinner className="size-5 text-muted-foreground" aria-label="Loading ticket" />
          )
        }
      </FactoryTicketLayout>
    );
  }
  const stage = stages.find((candidate) => candidate.id === ticket.stage_id);
  // Reopen moves a finished ticket to the first active stage, where tickets start.
  const reopenTo = activeStages(stages)[0];
  function save(event: FormEvent) {
    event.preventDefault();
    if (canEdit && title.trim() && !writePending) edit.mutate({ title: title.trim(), description });
  }
  const properties = (
    <div className="space-y-5">
      <dl className="grid grid-cols-[auto_minmax(0,1fr)] items-center gap-x-4 gap-y-3 text-sm">
        <dt className="text-muted-foreground">Stage</dt>
        <dd data-testid="factory-ticket-stage" className="flex min-w-0 items-center gap-2">
          {canEdit ? (
            <Select
              value={ticket.stage_id}
              disabled={writePending}
              onValueChange={(value) => changeStage.mutate(value)}
            >
              <SelectTrigger aria-label="Stage" size="sm" className="min-w-0 flex-1">
                <SelectValue>
                  <span className="flex min-w-0 items-center gap-1.5">
                    <StageIcon stage={stage} />
                    <span className="truncate">{stage?.name ?? ticket.stage_id}</span>
                  </span>
                </SelectValue>
              </SelectTrigger>
              <SelectContent position="popper" side="bottom" align="start">
                {activeStages(stages).length > 0 && (
                  <SelectGroup>
                    {activeStages(stages).map((candidate) => (
                      <SelectItem key={candidate.id} value={candidate.id}>
                        <StageIcon stage={candidate} />
                        {candidate.name}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                )}
                {endStages(stages).length > 0 && (
                  <SelectGroup>
                    <SelectLabel>Finish as</SelectLabel>
                    {endStages(stages).map((candidate) => (
                      <SelectItem key={candidate.id} value={candidate.id}>
                        <StageIcon stage={candidate} />
                        {candidate.name}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                )}
              </SelectContent>
            </Select>
          ) : (
            <Badge variant="outline">
              <StageIcon stage={stage} />
              {stage?.name ?? ticket.stage_id}
            </Badge>
          )}
          {canEdit && reopenTo !== undefined && isEndStage(stages, stage) && (
            <Button
              size="sm"
              variant="outline"
              className="shrink-0"
              disabled={writePending}
              title={`Move back to ${reopenTo.name}`}
              onClick={() => changeStage.mutate(reopenTo.id)}
            >
              <RotateCcwIcon aria-hidden /> Reopen
            </Button>
          )}
        </dd>
        {ticket.requested_by && (
          <>
            <dt className="text-muted-foreground">Requested by</dt>
            <dd className="min-w-0 break-words">{ticket.requested_by}</dd>
          </>
        )}
        <dt className="text-muted-foreground">Updated</dt>
        <dd>
          <SessionUpdatedLabel updatedAt={ticket.updated_at} />
        </dd>
        {typeof ticket.completed_at === "number" && (
          <>
            <dt className="text-muted-foreground">Finished</dt>
            <dd data-testid="factory-ticket-finished">
              <SessionUpdatedLabel updatedAt={ticket.completed_at} />
            </dd>
          </>
        )}
        <dt id={assigneeLabelId} className="self-start text-muted-foreground">
          Assignee
        </dt>
        <dd data-testid="factory-ticket-assignee" className="min-w-0">
          <TicketAssigneePicker
            labels={ticket.labels}
            identities={identities.data}
            canEdit={canEdit}
            write={assigneeWrite}
            labelId={assigneeLabelId}
          />
        </dd>
        {(ticket.labels.length > 0 || canEdit) && (
          <>
            <dt className="self-start text-muted-foreground">Labels</dt>
            <dd data-testid="factory-ticket-labels" className="flex min-w-0 items-start gap-1">
              <TicketLabelChips labels={ticket.labels} ask={ticket.ask} viewerId={viewerId} />
              {canEdit && <TicketLabelEditor labels={ticket.labels} write={labelWrite} />}
            </dd>
          </>
        )}
      </dl>
      <FactoryTicketPullRequests
        projectId={projectId}
        ticketId={ticketId}
        attachment={
          canEdit
            ? {
                pending: attaching,
                error:
                  attachmentResult?.variables?.sender.owner === factoryDraftSender().owner
                    ? attachmentResult.error
                    : undefined,
                failedUrl: attachmentResult?.variables?.url,
                submit: attachPullRequest,
              }
            : undefined
        }
      />
      <FactoryTicketRoles
        projectId={projectId}
        ticketId={ticketId}
        labels={ticket.labels}
        ask={ticket.ask}
        returnFocusSessionId={returnFocusSessionId}
        onFocusReturned={onFocusReturned}
      />
      <FactoryRelatedTickets
        projectId={projectId}
        ticketId={ticketId}
        relatedIds={ticket.related_ids ?? NO_RELATED}
        stages={stages}
      />
    </div>
  );
  return (
    <FactoryTicketLayout
      title={ticket.title}
      titleContent={
        canEdit && editing ? (
          <Input
            aria-label="Title"
            form={formId}
            value={title}
            maxLength={160}
            autoFocus
            disabled={writePending}
            className="min-w-0 flex-1 font-medium"
            onChange={(event) => setTitle(event.target.value)}
          />
        ) : undefined
      }
      properties={properties}
      actions={<CopyTicketLinkButton ticketId={ticketId} />}
      {...layout}
    >
      {(twoColumns) => (
        <>
          {!twoColumns && properties}
          <section aria-label="Description" className="flex flex-col gap-2">
            <div className="flex items-center gap-2">
              <h3 className="flex-1 text-sm font-medium text-muted-foreground">Description</h3>
              {canEdit && !editing && (
                <Button
                  ref={editor.editButtonRef}
                  variant="outline"
                  size="sm"
                  disabled={writePending}
                  onClick={() => editor.start(ticket)}
                >
                  <PencilIcon /> Edit
                </Button>
              )}
            </div>
            {canEdit && editing ? (
              <form id={formId} onSubmit={save} className="flex flex-col gap-3">
                <Textarea
                  aria-label="Description"
                  value={description}
                  maxLength={3000}
                  rows={6}
                  disabled={writePending}
                  onChange={(event) => setDescription(event.target.value)}
                />
                <div className="flex justify-end gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={writePending}
                    onClick={() => setEditing(false)}
                  >
                    Cancel
                  </Button>
                  <Button type="submit" size="sm" disabled={!title.trim() || writePending}>
                    {edit.isPending ? "Saving…" : "Save"}
                  </Button>
                </div>
              </form>
            ) : (
              <div data-testid="factory-ticket-description">
                {ticket.description ? (
                  <TicketMarkdown sessionId={leadSessionId}>{ticket.description}</TicketMarkdown>
                ) : (
                  <p className="text-sm text-muted-foreground">No description</p>
                )}
              </div>
            )}
          </section>
          {edit.isError && <WriteError error={edit.error} />}
          {changeStage.isError && <WriteError error={changeStage.error} />}
          {ticket.ask && (
            <FactoryTicketDecision
              ask={ticket.ask}
              viewerId={viewerId}
              requestedBy={ticket.requested_by}
              identities={identities.data}
              canAnswer={canEdit}
              answer={answer}
              onReply={() => {
                commentBox.current?.scrollIntoView({ block: "center" });
                commentBox.current?.focus();
              }}
            />
          )}
          <TicketActivity
            projectId={projectId}
            ticketId={ticketId}
            lastPosition={ticket.last_position}
            canEdit={canEdit}
            paused={activityPaused}
            viewerId={viewerId}
            fileSessionId={leadSessionId}
            roles={identities.data?.data ?? NO_ROLES}
            commentBox={commentBox}
          />
        </>
      )}
    </FactoryTicketLayout>
  );
}

/** A write to the ticket that refreshes it and the board, with its refusal kept for display. */
function useTicketWrite<TVariables>(
  projectId: string,
  ticketId: string,
  write: (variables: TVariables) => Promise<unknown>,
  {
    onDone,
    mutationKey,
  }: { onDone?: (variables: TVariables) => void; mutationKey?: MutationKey } = {},
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey,
    mutationFn: write,
    onSuccess: (_result, variables) => {
      void queryClient.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, ticketId) });
      void queryClient.invalidateQueries({ queryKey: factoryKeys.board(projectId) });
      onDone?.(variables);
    },
  });
}

function WriteError({ error }: { error: unknown }) {
  return (
    <p role="alert" className="text-sm text-destructive">
      {writeErrorMessage(error)}
    </p>
  );
}

function useTicketEditor(projectId: string, ticketId: string) {
  const formId = useId();
  const [editing, setEditing] = useState(false);
  const editButtonRef = useRef<HTMLButtonElement>(null);
  const wasEditing = useRef(false);
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const edit = useTicketWrite(
    projectId,
    ticketId,
    (changes: TicketEdit) => updateTicket(projectId, ticketId, changes),
    { onDone: () => setEditing(false) },
  );
  const changeStage = useTicketWrite(projectId, ticketId, (stageId: string) =>
    updateTicket(projectId, ticketId, { stage_id: stageId }),
  );
  const writePending = edit.isPending || changeStage.isPending;
  useEffect(() => {
    if (editing) wasEditing.current = true;
    else if (wasEditing.current && !writePending) {
      if (document.activeElement === document.body) editButtonRef.current?.focus();
      wasEditing.current = false;
    }
  }, [editing, writePending]);
  return {
    formId,
    editButtonRef,
    editing,
    setEditing,
    title,
    setTitle,
    description,
    setDescription,
    edit,
    changeStage,
    writePending,
    start: (ticket: Ticket) => {
      setTitle(ticket.title);
      setDescription(ticket.description);
      edit.reset();
      setEditing(true);
    },
  };
}

function TicketActivity({
  projectId,
  ticketId,
  lastPosition,
  canEdit,
  paused,
  viewerId,
  fileSessionId,
  roles,
  commentBox,
}: {
  projectId: string;
  ticketId: string;
  lastPosition: number;
  canEdit: boolean;
  paused: boolean;
  viewerId: string | null;
  fileSessionId: string | null;
  roles: readonly ProjectIdentity[];
  commentBox: RefObject<HTMLTextAreaElement | null>;
}) {
  const [text, setText] = useFactoryDraft(projectId, ticketId, "comment");
  const queryClient = useQueryClient();
  // One per ticket, so a post still pending when the panel reopens, or sign-in settles, isn't
  // made twice.
  const mutationKey = [...factoryKeys.ticket(projectId, ticketId), "comment"];
  const posting = useIsMutating({ mutationKey }) > 0;
  const comment = useTicketWrite(
    projectId,
    ticketId,
    ({ sent }: { sent: string; sender: FactoryDraftSender }) =>
      commentOnTicket(projectId, ticketId, sent.trim()),
    {
      mutationKey,
      onDone: ({ sent, sender }) =>
        clearSentFactoryDrafts(projectId, ticketId, { comment: sent }, sender),
    },
  );
  function post(event: FormEvent) {
    event.preventDefault();
    // Ctrl/Cmd+Enter submits even while the button is disabled, so a pending post is checked here.
    if (text.trim() && queryClient.isMutating({ mutationKey }) === 0) {
      comment.mutate({ sent: text, sender: factoryDraftSender() });
    }
  }
  return (
    <div className="flex flex-col gap-3">
      {!paused && (
        <FactoryTicketActivity
          projectId={projectId}
          ticketId={ticketId}
          lastPosition={lastPosition}
          viewerId={viewerId}
          fileSessionId={fileSessionId}
        />
      )}
      {canEdit && (
        <form onSubmit={post} className="flex flex-col gap-2">
          <RoleMentionTextarea
            ref={commentBox}
            aria-label="Comment"
            placeholder="Add a comment; @ mentions a role"
            value={text}
            maxLength={2000}
            rows={3}
            roles={roles}
            onValueChange={setText}
            onKeyDown={submitOnCommandEnter}
          />
          {comment.isError && <WriteError error={comment.error} />}
          <Button type="submit" size="sm" className="self-end" disabled={!text.trim() || posting}>
            {posting ? "Posting…" : "Comment"}
          </Button>
        </form>
      )}
    </div>
  );
}
