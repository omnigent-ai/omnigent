// A ticket's detail beside the board: its description, open ask, labels, roles and
// sessions, related tickets and activity. Editors edit, move, label and comment;
// everyone else reads.

import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentProps,
  type FormEvent,
  type KeyboardEvent,
  type RefObject,
  type ReactNode,
} from "react";
import { createPortal, flushSync } from "react-dom";
import {
  useIsMutating,
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
  type MutationKey,
} from "@tanstack/react-query";
import { RotateCcwIcon } from "lucide-react";
import { useChangeStatusByItem } from "@/components/pendingChange/changeStatus";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useViewerId } from "@/hooks/useViewerId";
import { useWorkspaceDraftOwner } from "@/lib/workspaceDraftOwner";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { canReturnFocusTo } from "@/lib/focusReturn";
import {
  isComposerAltNewlineKey,
  isComposerSendKey,
  readSubmitWithModEnter,
} from "@/lib/composerSendShortcutPreferences";
import { insertComposerText } from "@/lib/composerText";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import {
  commentOnTicket,
  approveTicketSignOff,
  reassignTicketOwner,
  canManageShares,
  type TicketOwnerChange,
  type TicketSignOffSubmission,
  factoryKeys,
  updateTicket,
  writeErrorMessage,
  type FactoryStage,
  type FactoryWorkRules,
  type Ticket,
  type TicketEdit,
  type ProjectIdentity,
} from "@/lib/factoryApi";
import { isSupersededWrite } from "@/lib/supersededWrite";
import { activeStages, endStages, isEndStage } from "@/lib/factoryStages";
import { isLastingRefusal } from "@/lib/queryRetry";
import { ApiError } from "@/lib/sessionsApi";
import { factoryUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { useSearchParams } from "@/lib/routing";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import { CopyTicketLinkButton, FactoryRelatedTickets } from "./FactoryRelatedTickets";
import { RoleMentionTextarea } from "./FactoryRoleMentions";
import { StageIcon } from "./FactoryStageAppearance";
import { isTicketPriority, TicketPriorityPicker } from "./FactoryTicketPriority";
import { FactoryTicketActivity, parseEventPosition } from "./FactoryTicketActivity";
import { useInitialUnreadPosition } from "./FactoryTicketUnreadDivider";
import {
  FactoryTicketAttachments,
  factoryTicketAttachmentsOptions,
} from "./FactoryTicketAttachments";
import { FactoryAvatar } from "./FactoryAvatar";
import { FactoryTicketDecision } from "./FactoryTicketDecisionPanel";
import { FactoryTicketWaitCard } from "./FactoryTicketWaitCard";
import { askCommentText } from "./factoryTicketEvents";
import {
  factoryTicketActivityOptions,
  getTrustedTicketActivityEvents,
  useLoadedTicketEvents,
} from "./useFactoryTicketActivity";
import type { ActivityData } from "./ticketActivityPages";
import { FactoryTicketSignOffs } from "./FactoryTicketSignOffs";
import { FactoryTicketFinalResult } from "./FactoryTicketFinalResult";
import {
  TicketAssigneePicker,
  TicketLabelChips,
  TicketLabelEditor,
} from "./FactoryTicketLabelControls";
import { ASSIGNEE_LABEL, labelWithKindName, personLabel, personName } from "./factoryTicketLabels";
import { FactoryTicketLayout } from "./FactoryTicketLayout";
import { ProjectLinkCreate } from "./ProjectLinks";
import {
  FactoryTicketTitle,
  FactoryTicketDescription,
  type TicketEditField,
} from "./FactoryTicketInlineEditor";
import {
  FactoryTicketPullRequests,
  factoryTicketPullRequestsOptions,
  refreshTicketPullRequests,
  useLoadedTicketPullRequests,
} from "./FactoryTicketPullRequests";
import { FactoryTicketRoles, useFactoryIdentities, useSessionReadable } from "./FactoryTicketRoles";
import {
  clearSentFactoryDrafts,
  dropFactoryDrafts,
  factoryDraftSender,
  useFactoryDraft,
  useFactoryDraftValue,
  type FactoryDraftSender,
} from "./factoryTicketDrafts";

import { factoryTicketQuery } from "./factoryTicketQuery";

import { FactoryTicketOwner } from "./FactoryTicketOwner";
import { FactoryTicketMediaEditor, useFactoryTicketMedia } from "./FactoryTicketMediaEditor";
import { TicketFileLevel } from "./FactoryTicketFileLink";
import { LEVEL_EDIT, LEVEL_READ } from "@/lib/permissionsApi";

import { ticketMediaEditorText, replaceTicketMediaText } from "./factoryTicketMediaFormat";
import { FactoryTicketNumberCopy, factoryTicketNumberWithFallback } from "./FactoryTicketNumber";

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

export function FactoryTicketPanel(props: ComponentProps<typeof FactoryTicketPanelBody>) {
  const level = props.permissionLevel ?? (props.canEdit ? LEVEL_EDIT : LEVEL_READ);
  return (
    <TicketFileLevel.Provider value={level}>
      <FactoryTicketPanelBody {...props} />
    </TicketFileLevel.Provider>
  );
}

function FactoryTicketPanelBody({
  projectId,
  ticketId,
  kinds,
  stages,
  stageSettingsFingerprint,
  canEdit,
  ownerHandoffsAvailable = false,
  activityPaused = false,
  returnFocusSessionId = null,
  onFocusReturned,
  onAvailabilityChange,
  permissionLevel,
  ...layout
}: {
  projectId: string;
  ticketId: string;
  kinds?: FactoryWorkRules["kinds"];
  stages: FactoryStage[];
  stageSettingsFingerprint?: string;
  canEdit: boolean;
  ownerHandoffsAvailable?: boolean;
  /** While a chat covers the ticket, its activity unmounts, so nothing marks it read. */
  activityPaused?: boolean;
  /** The role chat just closed, whose card takes focus back. */
  returnFocusSessionId?: string | null;
  onFocusReturned?: () => void;
  onAvailabilityChange?: (available: boolean) => void;
  permissionLevel?: number;
} & TicketPanelLayoutProps) {
  const client = useQueryClient();
  const [attachmentContainer] = useState(() => document.createElement("div"));
  const attachmentFocus = useRef<HTMLElement | null>(null);
  const placeAttachments = useCallback(
    (target: HTMLDivElement | null) => {
      const active = document.activeElement;
      if (active instanceof HTMLElement && attachmentContainer.contains(active))
        attachmentFocus.current = active;
      if (!target) return;
      // React owns the portal's children; only its otherwise-empty host moves between columns.
      target.appendChild(attachmentContainer);
      const pendingFocus = attachmentFocus.current;
      if (!pendingFocus) return;
      queueMicrotask(() => {
        if (attachmentFocus.current !== pendingFocus) return;
        attachmentFocus.current = null;
        const currentFocus = document.activeElement;
        if (currentFocus && currentFocus !== document.body && currentFocus !== pendingFocus) return;
        if (!canReturnFocusTo(pendingFocus)) return;
        pendingFocus.focus({ preventScroll: true });
      });
    },
    [attachmentContainer],
  );
  const [search, setSearch] = useSearchParams();
  // A role chat can change data while ticket activity is paused.
  // Refresh the ticket, attachments, linked pull requests and statuses on return.
  const wasPaused = useRef(activityPaused);
  useEffect(() => {
    if (wasPaused.current && !activityPaused) {
      void client.invalidateQueries({
        queryKey: factoryKeys.ticket(projectId, ticketId),
        exact: true,
      });
      void client.invalidateQueries({
        queryKey: factoryKeys.ticketAttachments(projectId, ticketId),
        exact: true,
      });
      void refreshTicketPullRequests(client, projectId, ticketId);
    }
    wasPaused.current = activityPaused;
  }, [activityPaused, client, projectId, ticketId]);
  const editor = useTicketEditor(projectId, ticketId, canEdit && !activityPaused);
  const viewerId = useViewerId();
  const identities = useFactoryIdentities(projectId);
  const loadedEvents = useLoadedTicketEvents(projectId, ticketId);
  const linkedPullRequests = useLoadedTicketPullRequests(projectId, ticketId);
  const [scrollRequest, setScrollRequest] = useState<{ position: number; count: number } | null>(
    null,
  );
  const assigneeLabelId = useId();
  const ownerReloadKey = factoryKeys.ticketOwnerReload(projectId, ticketId);
  const ownerWrite = useTicketWrite(projectId, ticketId, async (change: TicketOwnerChange) => {
    try {
      return await reassignTicketOwner(projectId, ticketId, change);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409)
        client.setQueryData(ownerReloadKey, error);
      throw error;
    }
  });
  const labelWrite = useTicketWrite(projectId, ticketId, (changes: TicketEdit) =>
    updateTicket(projectId, ticketId, changes),
  );
  const priorityWrite = useTicketWrite(projectId, ticketId, (changes: TicketEdit) =>
    updateTicket(projectId, ticketId, changes),
  );
  const assigneeWrite = useTicketWrite(projectId, ticketId, (changes: TicketEdit) =>
    updateTicket(projectId, ticketId, changes),
  );
  const answer = useTicketWrite(projectId, ticketId, (text: string) =>
    commentOnTicket(projectId, ticketId, text),
  );
  const signOff = useTicketWrite(projectId, ticketId, (submission: TicketSignOffSubmission) =>
    approveTicketSignOff(projectId, ticketId, submission),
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
  const { setEditing, setTitle, setDescription, changeStage, writePending } = editor;
  const removalRevision = useRef(0);
  const ticketKey = `${projectId}:${ticketId}`;
  const [opening, setOpening] = useState(() => ({ key: ticketKey, at: Date.now() }));
  if (opening.key !== ticketKey) setOpening({ key: ticketKey, at: Date.now() });
  const [removedKey, setRemovedKey] = useState<string | null>(null);
  const unavailable = removedKey === ticketKey;
  useEffect(() => {
    return factoryUpdatesSocket.subscribe((frame) => {
      if (
        frame.type === "ticket_removed" &&
        frame.project_id === projectId &&
        frame.ticket_id === ticketId
      ) {
        removalRevision.current += 1;
        // Disable the query before shared draft notifications can render it again.
        flushSync(() => setRemovedKey(`${projectId}:${ticketId}`));
        dropFactoryDrafts(projectId, ticketId);
        setEditing(false);
        setTitle(null);
        setDescription(null);
        // Details can still be loading before activity subscribes.
        client.removeQueries({ queryKey: factoryKeys.ticket(projectId, ticketId) });
      }
    });
  }, [projectId, ticketId, client, setEditing, setTitle, setDescription]);
  const ticketQuery = useQuery({
    ...factoryTicketQuery(client, projectId, ticketId),
    enabled: !unavailable,
  });
  useEffect(() => {
    if (!ticketId || !ticketQuery.isPending || unavailable) return;
    // Sections that join a prefetch inherit its retry, so the options carry it: only
    // transient errors retry, and a denied ticket costs one attempt per read.
    void client.prefetchInfiniteQuery(factoryTicketAttachmentsOptions(projectId, ticketId));
    void client.prefetchInfiniteQuery(factoryTicketPullRequestsOptions(projectId, ticketId));
  }, [client, projectId, ticketId, ticketQuery.isPending, unavailable]);
  const info = useServerInfo();
  const activityTarget = parseEventPosition(search.get("event"));
  const loadsOlder = info !== "loading" && info.factory_ticket_events_newest_first === true;
  const incremental = info !== "loading" && info.ticket_activity_push === true;
  const activityReady = info !== "loading" && !activityPaused && activityTarget === null;
  useEffect(() => {
    if (!ticketId || !ticketQuery.isPending || unavailable || !activityReady) return;
    void client.prefetchInfiniteQuery(
      factoryTicketActivityOptions(client, projectId, ticketId, loadsOlder, incremental),
    );
  }, [
    client,
    projectId,
    ticketId,
    ticketQuery.isPending,
    unavailable,
    activityReady,
    loadsOlder,
    incremental,
  ]);
  const updateDescriptionMedia = (update: (current: string) => string) =>
    ticketQuery.data && editor.change(ticketQuery.data, "description", update);
  const descriptionMedia = useFactoryTicketMedia(
    projectId,
    ticketId,
    "description",
    updateDescriptionMedia,
  );
  const accessLost = isLastingRefusal(ticketQuery.error);
  useEffect(() => {
    if (accessLost) setEditing(false);
  }, [accessLost, setEditing]);
  useEffect(() => {
    if (accessLost || unavailable) onAvailabilityChange?.(false);
    else if (ticketQuery.isSuccess) onAvailabilityChange?.(true);
  }, [accessLost, unavailable, ticketQuery.isSuccess, onAvailabilityChange]);
  const commentBox = useRef<HTMLTextAreaElement>(null);
  const ticket = unavailable || accessLost ? undefined : ticketQuery.data;
  const ask = ticket?.ask;
  const loadedAskText =
    typeof ask?.position === "number" ? askCommentText(loadedEvents, ask.position) : null;
  const askKey = JSON.stringify([ticketKey, ask?.position, ask?.raised_at, ask?.question]);
  // Retain only the readable ticket's current ask text when historical window pages expire.
  const [retainedAsk, setRetainedAsk] = useState({ key: askKey, text: loadedAskText });
  if (retainedAsk.key !== askKey || (loadedAskText !== null && loadedAskText !== retainedAsk.text))
    setRetainedAsk({ key: askKey, text: loadedAskText });
  const fullAskText = loadedAskText ?? (retainedAsk.key === askKey ? retainedAsk.text : null);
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
  const { title, description } = editor.fields(ticket);
  const titleError = editor.error("title");
  const descriptionError = editor.error("description");
  function save(event: FormEvent) {
    event.preventDefault();
    if (canEdit && ticket && !descriptionMedia.isBlocked() && description.length <= 3000)
      editor.save(ticket, "description");
  }
  const barPrefix = factoryTicketNumberWithFallback(ticket.number, stage?.name ?? ticket.stage_id);
  // The Assignee picker already shows who has the ticket, so the labels row leaves it out.
  const rowLabels = ticket.labels
    .filter((label) => label.key !== ASSIGNEE_LABEL)
    .map((label) => labelWithKindName(label, kinds));
  const attachments = (
    <FactoryTicketAttachments
      projectId={projectId}
      ticketId={ticketId}
      openedAt={opening.at}
      canEdit={canEdit}
      level={permissionLevel}
    />
  );
  const properties = (twoColumns: boolean) => (
    <>
      <section aria-label="Ticket details" className="w-full">
        <dl className="flex flex-wrap items-center gap-x-3 gap-y-2 text-sm group-data-[columns=2]/ticket:grid group-data-[columns=2]/ticket:grid-cols-[auto_minmax(0,1fr)] group-data-[columns=2]/ticket:gap-y-3">
          <div className="flex min-w-0 items-center gap-2 group-data-[columns=2]/ticket:contents">
            <dt className="sr-only group-data-[columns=2]/ticket:not-sr-only group-data-[columns=2]/ticket:text-muted-foreground">
              Stage
            </dt>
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
          </div>
          {isTicketPriority(ticket.priority) && (
            <div className="flex min-w-0 items-center gap-2 group-data-[columns=2]/ticket:contents">
              <dt className="sr-only group-data-[columns=2]/ticket:not-sr-only group-data-[columns=2]/ticket:text-muted-foreground">
                Priority
              </dt>
              <dd className="min-w-0">
                <TicketPriorityPicker
                  key={ticketKey}
                  ticketId={ticketId}
                  priority={ticket.priority}
                  canEdit={canEdit}
                  active={!activityPaused}
                  write={priorityWrite}
                />
              </dd>
            </div>
          )}
          {typeof ticket.completed_at === "number" && (
            <div className="flex min-w-0 items-center gap-2 group-data-[columns=2]/ticket:contents">
              <dt className="text-muted-foreground">Finished</dt>
              <dd data-testid="factory-ticket-finished">
                <SessionUpdatedLabel updatedAt={ticket.completed_at} />
              </dd>
            </div>
          )}
          {/* The label takes the picker's height, so it centers on it and stays there above an error. */}
          <div className="group/assignee flex min-w-0 items-center gap-2 group-data-[columns=2]/ticket:contents">
            <dt
              id={assigneeLabelId}
              className="self-start text-muted-foreground group-has-[[data-slot=select-trigger]]/assignee:leading-7"
            >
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
          </div>
          <div className="flex w-full min-w-0 items-center gap-2 group-data-[columns=2]/ticket:contents">
            <FactoryTicketOwner
              projectId={projectId}
              ticket={ticket}
              viewerId={viewerId}
              canManage={canManageShares(permissionLevel ?? 0) && ownerHandoffsAvailable}
              write={ownerWrite}
            />
          </div>
          {ticket.requested_by && (
            <div className="flex min-w-0 items-center gap-2 group-data-[columns=2]/ticket:contents">
              <dt className="text-muted-foreground">Requested by</dt>
              <dd
                className="inline-flex min-w-0 items-center gap-1 break-words"
                title={ticket.requested_by}
              >
                <FactoryAvatar
                  name={personName(ticket.requested_by)}
                  colorKey={ticket.requested_by}
                />
                <span className="truncate">{personLabel(ticket.requested_by, viewerId)}</span>
              </dd>
            </div>
          )}
          <div className="flex min-w-0 items-center gap-2 group-data-[columns=2]/ticket:contents">
            <dt className="text-muted-foreground">Updated</dt>
            <dd>
              <SessionUpdatedLabel updatedAt={ticket.updated_at} />
            </dd>
          </div>
          {(rowLabels.length > 0 || canEdit) && (
            <div className="flex w-full min-w-0 items-start gap-2 group-data-[columns=2]/ticket:contents">
              <dt className="sr-only self-start group-data-[columns=2]/ticket:not-sr-only group-data-[columns=2]/ticket:text-muted-foreground">
                Labels
              </dt>
              <dd data-testid="factory-ticket-labels" className="flex min-w-0 items-start gap-1">
                <TicketLabelChips
                  labels={rowLabels}
                  ask={ticket.ask}
                  viewerId={viewerId}
                  fullTextTooltips
                >
                  {canEdit && <TicketLabelEditor labels={ticket.labels} write={labelWrite} />}
                </TicketLabelChips>
              </dd>
            </div>
          )}
        </dl>
      </section>
      <div className="w-full empty:hidden">
        <FactoryTicketRoles
          projectId={projectId}
          ticketId={ticketId}
          labels={ticket.labels}
          ask={ticket.ask}
          viewerId={viewerId}
          returnFocusSessionId={returnFocusSessionId}
          onFocusReturned={onFocusReturned}
        />
      </div>
      <div className="w-full empty:hidden">
        <FactoryTicketPullRequests
          projectId={projectId}
          ticketId={ticketId}
          openedAt={opening.at}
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
      </div>
      {twoColumns && <div ref={placeAttachments} className="w-full has-[>div:empty]:hidden" />}
      <div className="w-full empty:hidden">
        <FactoryRelatedTickets
          projectId={projectId}
          ticketId={ticketId}
          relatedIds={ticket.related_ids ?? NO_RELATED}
          stages={stages}
        />
      </div>
    </>
  );
  const renderAsk = (pendingSignOffs?: ReactNode, hasSignableApproval = false) =>
    ticket.ask ? (
      <FactoryTicketDecision
        projectId={projectId}
        ask={ticket.ask}
        hasSignableApproval={hasSignableApproval}
        linkedPullRequests={linkedPullRequests}
        viewerId={viewerId}
        identities={identities.data}
        canAnswer={canEdit}
        answer={answer}
        onReply={() => {
          commentBox.current?.focus({ preventScroll: true });
        }}
        askText={fullAskText}
        onShowAsk={(position) => {
          // The timeline seeks to, scrolls to and highlights the linked entry, and
          // scrolls again on each request, even when that entry was already linked.
          if (search.get("event") !== String(position))
            setSearch((current) => {
              const next = new URLSearchParams(current);
              next.set("event", String(position));
              return next;
            });
          setScrollRequest((current) => ({
            position,
            count: (current?.count ?? 0) + 1,
          }));
        }}
      >
        {pendingSignOffs}
      </FactoryTicketDecision>
    ) : null;
  return (
    <FactoryTicketLayout
      title={ticket.title}
      titleContent={
        <div
          className="flex min-w-0 items-baseline gap-1.5 text-sm text-muted-foreground"
          title={`${barPrefix} · ${ticket.title}`}
        >
          <span className="min-w-0 max-w-[60%] shrink truncate tabular-nums">{barPrefix} · </span>
          <span className="min-w-0 flex-1 truncate font-medium text-foreground">
            {ticket.title}
          </span>
        </div>
      }
      heading={
        <div className="flex w-full min-w-0 flex-col gap-2">
          <FactoryTicketNumberCopy
            number={ticket.number}
            ticketId={ticketId}
            projectId={projectId}
          />
          <FactoryTicketTitle
            title={ticket.title}
            value={title}
            inputRef={editor.titleInputRef}
            triggerRef={editor.titleTriggerRef}
            canEdit={canEdit}
            editing={editor.editing.title}
            busy={editor.busy.title}
            error={titleError ? writeErrorMessage(titleError) : undefined}
            onChange={(value) => editor.change(ticket, "title", value)}
            onCommit={() => editor.commitTitle(ticket)}
            onStart={(field) => editor.start(ticket, field)}
            onCancel={() => editor.cancel("title")}
          />
          <div className="flex w-full flex-col gap-2 empty:hidden">
            {ticket.ask?.reason === "question" && renderAsk()}
            <FactoryTicketSignOffs
              key={`${projectId}:${ticketId}:${viewerId}`}
              projectId={projectId}
              ticket={ticket}
              viewerId={viewerId}
              active={!activityPaused}
              updating={ticketQuery.isFetching}
              approve={signOff}
              renderAsk={ticket.ask && ticket.ask.reason !== "question" ? renderAsk : undefined}
            />
          </div>
        </div>
      }
      properties={properties}
      scrollKey={
        activityPaused ? undefined : JSON.stringify(["factory-ticket", projectId, ticketId])
      }
      restoreScroll={parseEventPosition(search.get("event")) === null}
      actions={
        <CopyTicketLinkButton ticketId={ticketId} projectId={projectId} number={ticket.number} />
      }
      footer={
        canEdit && (
          <TicketComment
            projectId={projectId}
            ticketId={ticketId}
            canEdit={canEdit}
            roles={identities.data?.data ?? NO_ROLES}
            commentBox={commentBox}
          />
        )
      }
      {...layout}
    >
      {(twoColumns) => (
        <div className="flex w-full min-w-0 flex-col gap-5">
          {createPortal(attachments, attachmentContainer)}
          <FactoryTicketDescription
            description={ticket.description}
            value={ticketMediaEditorText(description, projectId)}
            inputRef={editor.descriptionInputRef}
            triggerRef={editor.descriptionTriggerRef}
            sessionId={leadSessionId}
            projectId={projectId}
            renderMediaEditor={(input) => (
              <FactoryTicketMediaEditor
                projectId={projectId}
                text={description}
                updateText={updateDescriptionMedia}
                media={descriptionMedia}
                disabled={editor.busy.description}
              >
                {input}
              </FactoryTicketMediaEditor>
            )}
            canEdit={canEdit}
            editing={editor.editing.description}
            busy={editor.busy.description || descriptionMedia.pending}
            saving={editor.savingDescription}
            canSave={
              editor.isDirty(ticket, "description") &&
              !descriptionMedia.blocked &&
              description.length <= 3000
            }
            error={
              description.length > 3000
                ? "Shorten the description to 3000 characters before saving."
                : descriptionError
                  ? writeErrorMessage(descriptionError)
                  : undefined
            }
            onChange={(value) =>
              updateDescriptionMedia((current) => replaceTicketMediaText(current, value, projectId))
            }
            onStart={(field) => editor.start(ticket, field)}
            onSave={save}
            onCancel={() => {
              if (!descriptionMedia.pending) {
                descriptionMedia.discard();
                editor.cancel("description");
              }
            }}
          />
          <FactoryTicketWaitCard projectId={projectId} labels={ticket.labels} />
          {isEndStage(stages, stage) && (
            <FactoryTicketFinalResult
              projectId={projectId}
              ticket={ticket}
              fingerprint={stageSettingsFingerprint ?? null}
              active={!activityPaused}
              updating={ticketQuery.isFetching}
              fallbackSessionId={leadSessionId}
            />
          )}
          {changeStage.isError && !isSupersededWrite(changeStage.error) && (
            <WriteError error={changeStage.error} />
          )}
          {!twoColumns && <div ref={placeAttachments} className="w-full has-[>div:empty]:hidden" />}
          <TicketActivity
            projectId={projectId}
            ticketId={ticketId}
            openedAt={opening.at}
            lastPosition={ticket.last_position}
            paused={activityPaused}
            viewerId={viewerId}
            fileSessionId={leadSessionId}
            scrollRequest={scrollRequest}
          />
        </div>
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
    keepFailures = false,
  }: {
    onDone?: (variables: TVariables) => void;
    mutationKey?: MutationKey;
    keepFailures?: boolean;
  } = {},
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey,
    ...(keepFailures ? { gcTime: Number.POSITIVE_INFINITY } : {}),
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

interface TicketEditFields {
  title: string;
  description: string;
}

/** One field's save: the title and the description each save on their own. */
interface TicketEditSubmission {
  sent: Partial<TicketEditFields>;
  sender: FactoryDraftSender;
  scope: string;
}

const EDIT_FIELDS = ["title", "description"] as const;
const NO_FIELDS: Record<TicketEditField, boolean> = { title: false, description: false };

function submittedField({ sent }: TicketEditSubmission): TicketEditField {
  return sent.title !== undefined ? "title" : "description";
}

function useTicketEditor(projectId: string, ticketId: string, active: boolean) {
  const owner = useWorkspaceDraftOwner();
  const scope = JSON.stringify([owner, projectId, ticketId]);
  const [localEdit, setLocalEdit] = useState<
    | (TicketEditFields & {
        scope: string;
        baseline: TicketEditFields;
        draftBacked: Record<TicketEditField, boolean>;
        open: Record<TicketEditField, boolean>;
      })
    | null
  >(null);
  const [draftTitle, setTitle] = useFactoryDraftValue(projectId, ticketId, "title");
  const [draftDescription, setDescription] = useFactoryDraftValue(
    projectId,
    ticketId,
    "description",
  );
  const drafted = { title: draftTitle, description: draftDescription };
  const local = localEdit?.scope === scope ? localEdit : null;
  // A stored draft keeps its field open; a field whose draft was cleared elsewhere closes.
  const isEditing = (field: TicketEditField) =>
    drafted[field] !== null || (local !== null && local.open[field] && !local.draftBacked[field]);
  const editingTitle = isEditing("title");
  const editingDescription = isEditing("description");
  // A closed field ignores a late commit, e.g. a blur fired as its input unmounts.
  const closed = useRef<Record<TicketEditField, boolean>>({ title: false, description: false });
  const setEditing = useCallback((next: boolean) => {
    if (next) return;
    closed.current = { title: true, description: true };
    setLocalEdit(null);
  }, []);
  function fields(ticket: Ticket): TicketEditFields {
    return {
      title:
        draftTitle ?? (local?.draftBacked.title ? ticket.title : (local?.title ?? ticket.title)),
      description:
        draftDescription ??
        (local?.draftBacked.description
          ? ticket.description
          : (local?.description ?? ticket.description)),
    };
  }
  function differs(field: TicketEditField, value: string, baseline: TicketEditFields) {
    return field === "title"
      ? value.trim() !== baseline.title.trim()
      : value !== baseline.description;
  }
  /** The value a save of `field` sends, or undefined when it hasn't changed. */
  function fieldChange(ticket: Ticket, field: TicketEditField): string | undefined {
    const current = fields(ticket)[field];
    const baseline = local?.baseline ?? ticket;
    const localOnly = local && !local.draftBacked[field] && differs(field, local[field], baseline);
    if ((drafted[field] !== null || localOnly) && differs(field, current, baseline))
      return field === "title" ? current.trim() : current;
    return undefined;
  }
  function closeField(field: TicketEditField, editScope = scope) {
    closed.current[field] = true;
    setLocalEdit((current) =>
      current?.scope === editScope
        ? {
            ...current,
            [field]: current.baseline[field],
            draftBacked: { ...current.draftBacked, [field]: false },
            open: { ...current.open, [field]: false },
          }
        : current,
    );
  }
  const titleInputRef = useRef<HTMLInputElement>(null);
  const descriptionInputRef = useRef<HTMLTextAreaElement>(null);
  const titleTriggerRef = useRef<HTMLButtonElement>(null);
  const descriptionTriggerRef = useRef<HTMLButtonElement>(null);
  const focusRequest = useRef<TicketEditField | null>(null);
  const wasEditing = useRef<Record<TicketEditField, string | null>>({
    title: null,
    description: null,
  });
  const queryClient = useQueryClient();
  const mutationKey = [...factoryKeys.ticket(projectId, ticketId), "edit"];
  const pendingFields = useMutationState({
    filters: { mutationKey, exact: true, status: "pending" },
    select: (mutation) => {
      const submission = mutation.state.variables as TicketEditSubmission | undefined;
      return submission ? submittedField(submission) : null;
    },
  });
  const savingTitle = pendingFields.includes("title");
  const savingDescription = pendingFields.includes("description");
  const statuses = useChangeStatusByItem<TicketEditSubmission>(
    mutationKey,
    ({ sender }) => sender.owner === owner,
    submittedField,
  );
  const failure = (field: TicketEditField) => {
    const status = statuses.get(field);
    return status?.kind === "failed" ? status : null;
  };
  function savePending(field: TicketEditField) {
    return queryClient
      .getMutationCache()
      .findAll({ mutationKey, exact: true, status: "pending" })
      .some((mutation) => {
        const submission = mutation.state.variables as TicketEditSubmission | undefined;
        return submission !== undefined && submittedField(submission) === field;
      });
  }
  const edit = useTicketWrite(
    projectId,
    ticketId,
    ({ sent }: TicketEditSubmission) => updateTicket(projectId, ticketId, sent),
    {
      mutationKey,
      keepFailures: true,
      onDone: (submission) => {
        const { sent, sender, scope: submittedScope } = submission;
        const field = submittedField(submission);
        const value = sent[field];
        if (value !== undefined)
          clearSentFactoryDrafts(projectId, ticketId, { [field]: value }, sender);
        const cache = queryClient.getMutationCache();
        // This save is still pending here, so it becomes the one bounded success kept for its
        // field until this owner lands another edit of it. Other pending attempts remain.
        for (const mutation of cache.findAll({ mutationKey, exact: true })) {
          const earlier = mutation.state.variables as TicketEditSubmission | undefined;
          if (
            mutation.state.status !== "pending" &&
            earlier?.sender.owner === sender.owner &&
            submittedField(earlier) === field
          )
            cache.remove(mutation);
        }
        closeField(field, submittedScope);
      },
    },
  );
  const changeStage = useTicketWrite(projectId, ticketId, (stageId: string) =>
    updateTicket(projectId, ticketId, { stage_id: stageId }),
  );
  const saving = pendingFields.length > 0;
  const writePending = saving || changeStage.isPending;
  const busy = {
    title: savingTitle || changeStage.isPending,
    description: savingDescription || changeStage.isPending,
  };
  useLayoutEffect(() => {
    const request = focusRequest.current;
    focusRequest.current = null;
    if (request && isEditing(request) && active) {
      const input = request === "title" ? titleInputRef.current : descriptionInputRef.current;
      if (canReturnFocusTo(input)) input.focus();
    }
  });
  useEffect(() => {
    const fieldStates = {
      title: { open: editingTitle, saving: savingTitle, trigger: titleTriggerRef },
      description: {
        open: editingDescription,
        saving: savingDescription,
        trigger: descriptionTriggerRef,
      },
    };
    for (const field of EDIT_FIELDS) {
      const { open, saving: fieldSaving, trigger } = fieldStates[field];
      if (open) {
        // A field a stored draft reopens takes commits again, as one the pencil opens does.
        if (wasEditing.current[field] !== scope) closed.current[field] = false;
        wasEditing.current[field] = scope;
      } else if (wasEditing.current[field] === scope && !fieldSaving) {
        const element = trigger.current;
        if (active && document.activeElement === document.body && canReturnFocusTo(element))
          element.focus();
        wasEditing.current[field] = null;
      }
    }
  }, [active, editingTitle, editingDescription, savingTitle, savingDescription, scope]);
  function cancel(field: TicketEditField) {
    if (busy[field]) return;
    (field === "title" ? setTitle : setDescription)(null);
    closeField(field);
    failure(field)?.dismiss();
  }
  function save(ticket: Ticket, field: TicketEditField) {
    const value = fieldChange(ticket, field);
    if (
      value === undefined ||
      (field === "title" && !value) ||
      changeStage.isPending ||
      savePending(field)
    )
      return;
    edit.mutate({ sent: { [field]: value }, sender: factoryDraftSender(), scope });
  }
  return {
    titleInputRef,
    descriptionInputRef,
    titleTriggerRef,
    descriptionTriggerRef,
    editing: { title: editingTitle, description: editingDescription },
    busy,
    setEditing,
    fields,
    setTitle,
    setDescription,
    changeStage,
    writePending,
    savingDescription,
    error: (field: TicketEditField) => (isEditing(field) ? (failure(field)?.error ?? null) : null),
    start: (ticket: Ticket, field: TicketEditField) => {
      if (busy[field]) return;
      closed.current[field] = false;
      if (!isEditing(field)) {
        setLocalEdit((current) => {
          const base =
            current?.scope === scope
              ? current
              : {
                  scope,
                  title: ticket.title,
                  description: ticket.description,
                  baseline: { title: ticket.title, description: ticket.description },
                  draftBacked: NO_FIELDS,
                  open: NO_FIELDS,
                };
          return {
            ...base,
            [field]: ticket[field],
            baseline: { ...base.baseline, [field]: ticket[field] },
            draftBacked: { ...base.draftBacked, [field]: false },
            open: { ...base.open, [field]: true },
          };
        });
      }
      edit.reset();
      failure(field)?.dismiss();
      focusRequest.current = field;
    },
    isDirty: (ticket: Ticket, field: TicketEditField) => fieldChange(ticket, field) !== undefined,
    change: (
      ticket: Ticket,
      field: TicketEditField,
      update: string | ((current: string) => string),
    ) => {
      closed.current[field] = false;
      const baseline = local?.baseline ?? { title: ticket.title, description: ticket.description };
      (field === "title" ? setTitle : setDescription)((current) => {
        const value =
          typeof update === "function" ? update(current ?? fields(ticket)[field]) : update;
        const next = { ...fields(ticket), [field]: value };
        const changed = differs(field, value, baseline);
        const draftBacked = {
          title: (local?.draftBacked.title ?? false) || draftTitle !== null,
          description: (local?.draftBacked.description ?? false) || draftDescription !== null,
        };
        draftBacked[field] = changed;
        const open = { ...(local?.open ?? NO_FIELDS), [field]: true };
        setLocalEdit({ scope, ...next, baseline, draftBacked, open });
        return changed ? value : null;
      });
    },
    cancel,
    save,
    /** Enter, ✓ or leaving the field: saves a changed title, else just closes the editor. */
    commitTitle: (ticket: Ticket) => {
      if (busy.title || closed.current.title) return;
      if (fieldChange(ticket, "title")) save(ticket, "title");
      else cancel("title");
    },
  };
}

function TicketActivity({
  projectId,
  ticketId,
  openedAt,
  lastPosition,
  paused,
  viewerId,
  fileSessionId,
  scrollRequest,
}: {
  projectId: string;
  ticketId: string;
  openedAt: number;
  lastPosition: number;
  paused: boolean;
  viewerId: string | null;
  fileSessionId: string | null;
  scrollRequest: { position: number; count: number } | null;
}) {
  const firstUnreadPosition = useInitialUnreadPosition(projectId, ticketId, viewerId, paused);
  return paused ? null : (
    <FactoryTicketActivity
      projectId={projectId}
      ticketId={ticketId}
      openedAt={openedAt}
      lastPosition={lastPosition}
      firstUnreadPosition={firstUnreadPosition}
      viewerId={viewerId}
      fileSessionId={fileSessionId}
      scrollRequest={scrollRequest}
    />
  );
}

function TicketComment({
  projectId,
  ticketId,
  canEdit,
  roles,
  commentBox,
}: {
  projectId: string;
  ticketId: string;
  canEdit: boolean;
  roles: readonly ProjectIdentity[];
  commentBox: RefObject<HTMLTextAreaElement | null>;
}) {
  const [text, setText] = useFactoryDraft(projectId, ticketId, "comment");
  const isMobile = useIsMobileViewport();
  const media = useFactoryTicketMedia(projectId, ticketId, "comment", setText);
  const queryClient = useQueryClient();
  // One per ticket, so a post still pending when the panel reopens, or sign-in settles, isn't
  // made twice.
  const mutationKey = [...factoryKeys.ticket(projectId, ticketId), "comment"];
  const posting = useIsMutating({ mutationKey }) > 0;
  const comment = useMutation({
    mutationKey,
    mutationFn: ({ sent }: { sent: string; sender: FactoryDraftSender }) =>
      commentOnTicket(projectId, ticketId, sent.trim()),
    onSuccess: async ({ ticket }, { sent, sender }) => {
      const queryKey = factoryKeys.ticket(projectId, ticketId);
      // The response has the detail GET's fields; an older in-flight read must not replace it.
      await queryClient.cancelQueries({ queryKey, exact: true });
      const applied = queryClient.setQueryData<Ticket>(queryKey, (current) =>
        !current || current.last_position > ticket.last_position ? current : ticket,
      );
      // Activity may still be ahead even after a catch-up read exhausted its retries.
      const activityAhead =
        applied !== undefined &&
        queryClient
          .getQueriesData<ActivityData>({ queryKey: [...queryKey, "events"] })
          .some(([, data]) =>
            getTrustedTicketActivityEvents(data).some(
              (event) => event.position > applied.last_position,
            ),
          );
      if (applied === undefined || activityAhead)
        void queryClient.invalidateQueries({ queryKey, exact: true });
      // A comment can also settle labels, so read all new events to preserve contiguous history.
      void queryClient.invalidateQueries({ queryKey: [...queryKey, "events"] });
      // Board pages add viewer-specific status and filter membership absent from the response.
      void queryClient.invalidateQueries({ queryKey: factoryKeys.board(projectId) });
      clearSentFactoryDrafts(projectId, ticketId, { comment: sent }, sender);
    },
  });
  function post(event: FormEvent) {
    event.preventDefault();
    // Keyboard submits can arrive while the button is disabled.
    if (
      canEdit &&
      text.trim() &&
      text.length <= 2000 &&
      !media.isBlocked() &&
      queryClient.isMutating({ mutationKey }) === 0
    ) {
      comment.mutate({ sent: text, sender: factoryDraftSender() });
    }
  }
  function commentKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.defaultPrevented || isImeCompositionKeyEvent(event)) return;
    if (isComposerAltNewlineKey(event)) {
      event.preventDefault();
      const input = event.currentTarget;
      const retainedLength = input.value.length - (input.selectionEnd - input.selectionStart);
      if (input.maxLength < 0 || retainedLength < input.maxLength) insertComposerText(input, "\n");
    } else if (isComposerSendKey(event, readSubmitWithModEnter(), isMobile)) {
      event.preventDefault();
      if (!event.repeat) event.currentTarget.form?.requestSubmit();
    }
  }
  return (
    <form
      onSubmit={post}
      className="flex min-w-0 flex-col gap-2 rounded-xl border p-2 focus-within:border-ring focus-within:ring-2 focus-within:ring-ring/50"
    >
      <FactoryTicketMediaEditor
        projectId={projectId}
        text={text}
        updateText={setText}
        media={media}
        disabled={posting}
        mediaClassName="max-h-[min(12rem,25dvh)] overflow-y-auto overscroll-contain"
        toolbarStart={
          <ProjectLinkCreate projectId={projectId} ticketId={ticketId} compact disabled={posting} />
        }
        toolbarEnd={
          <Button
            type="submit"
            size="sm"
            disabled={!text.trim() || posting || media.blocked || text.length > 2000}
          >
            {posting ? "Posting…" : "Comment"}
          </Button>
        }
      >
        <RoleMentionTextarea
          ref={commentBox}
          aria-label="Comment"
          placeholder="Add a comment; @ mentions a role"
          value={ticketMediaEditorText(text, projectId)}
          maxLength={2000}
          rows={3}
          className="max-h-[min(10rem,20dvh)] resize-none border-0 bg-transparent shadow-none focus-visible:ring-0 dark:bg-transparent"
          placement="top"
          roles={roles}
          onValueChange={(value) =>
            setText((current) => replaceTicketMediaText(current, value, projectId))
          }
          onKeyDown={commentKeyDown}
        />
      </FactoryTicketMediaEditor>
      {text.length > 2000 && (
        <p role="alert" className="text-sm text-destructive">
          Shorten the comment to 2000 characters before posting.
        </p>
      )}
      {comment.isError && <WriteError error={comment.error} />}
    </form>
  );
}
