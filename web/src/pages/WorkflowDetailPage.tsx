/**
 * A workflow's plan, its planning conversation, and the sessions that ran it.
 * Drafts become runnable when the user saves the agent's proposed plan. Someone a
 * workflow is shared with sees it read-only, with Run and Clone, and their own runs.
 */

import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import {
  ChevronDownIcon,
  ChevronLeftIcon,
  ClockIcon,
  CopyIcon,
  Loader2Icon,
  PencilIcon,
  PlayIcon,
  SaveIcon,
  ShareIcon,
  Trash2Icon,
  WorkflowIcon,
} from "lucide-react";

import { DisabledActionTooltip } from "@/components/DisabledActionTooltip";
import { KeyboardShortcutTooltip } from "@/components/KeyboardShortcut";
import { PageScroll } from "@/components/PageScroll";
import { PermissionsModal } from "@/components/PermissionsModal";
import { CreateScheduledTaskDialog } from "@/components/scheduled/CreateScheduledTaskDialog";
import { CardRadioGroup } from "@/components/theme/CardRadioGroup";
import { DeleteWorkflowDialog } from "@/components/workflows/DeleteWorkflowDialog";
import { WorkflowAutomations } from "@/components/workflows/WorkflowAutomations";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import { showToast } from "@/components/ui/toast";
import {
  type WorkflowSessionRequest,
  WorkflowSessionDialog,
} from "@/components/workflows/WorkflowSessionDialog";
import { WorkflowRunRow } from "@/components/workflows/WorkflowRunRow";
import {
  WorkflowStepDialog,
  type WorkflowStepEdit,
} from "@/components/workflows/WorkflowStepDialog";
import { WorkflowStepsGraph } from "@/components/workflows/WorkflowStepsGraph";
import { useNow } from "@/hooks/useNow";
import {
  useCloneWorkflow,
  useWorkflow,
  useWorkflowRuns,
  useSaveWorkflowDescription,
  useSaveWorkflowPlan,
  WorkflowNotFoundError,
} from "@/hooks/useWorkflow";
import { useJournalEntryPosition, useSessionJournal } from "@/hooks/useSessionJournal";
import { useAutomationsEnabled } from "@/hooks/useConversations";
import { useSession } from "@/hooks/useSession";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  type PlanningChatComment,
  WorkflowPlanningChat,
} from "@/components/workflows/WorkflowPlanningChat";
import { automationPagePath } from "@/lib/automationFromSession";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isSharingOff, SHARING_OFF_REASON } from "@/lib/capabilities";
import { UNSHAREABLE_WORKFLOW_MESSAGE, workflowSharingAvailable } from "@/lib/permissionsApi";
import { Link, useNavigate, useParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { currentPlan, planDescription, planSteps } from "@/lib/sessionJournal";
import { stepCommentMessage } from "@/lib/workflow";
import type { WorkflowStep } from "@/lib/workflowGraphLayout";
import { ApiError } from "@/lib/sessionsApi";
import { useChatStore } from "@/store/chatStore";

// The planning chat's outline flash lasts as long as `.animate-user-msg-flash`.
const PLANNING_CHAT_FLASH_MS = 800;

/** Why a step can't be edited while the planning chat's proposal waits for Save plan. */
const UNSAVED_PROPOSAL_REASON =
  "Save the proposed plan before editing a step, or comment on it for the planning chat.";
/** Why a step can't be edited before the planning chat's proposal, which a save sets aside, loads. */
const PROPOSAL_LOADING_REASON = "Loading the planning chat’s proposal…";
const STEP_REMOVED_ELSEWHERE_MESSAGE =
  "This step was removed elsewhere. Close this to see the latest plan.";
const STEP_CHANGED_ELSEWHERE_MESSAGE =
  "This step was changed elsewhere. Close this and open it again to see the latest.";
const STEP_SAVED_PROPOSAL_KEPT_MESSAGE =
  "Step saved. The description changed elsewhere, so the planning chat’s proposal is still shown. Saving it would undo this edit.";
const PROPOSAL_UNREADABLE_REASON =
  "Couldn’t load the planning chat’s proposal, so this step can’t be edited here yet. You can still comment on it.";
/** Why a step can't be edited on a server too old to set the proposal aside, which would undo it. */
const SERVER_TOO_OLD_REASON =
  "Editing a step here needs a newer server while the planning chat has a proposal. You can still comment on it.";
/** Why a step that a saved plan has since dropped can't be edited. */
const STEP_REMOVED_REASON =
  "This step is no longer in the saved plan. You can still comment on it for the planning chat.";

/** Why someone a workflow is shared with can't take each action only its owner takes. */
const OWNER_ONLY_REASONS = {
  edit: "Only the workflow's owner can edit it.",
  share: "Only the workflow's owner can share it.",
  delete: "Only the workflow's owner can delete it.",
} as const;

export function WorkflowDetailPage() {
  const { workflowId = "" } = useParams<{ workflowId: string }>();
  // Remount per workflow, so dialogs and pages of runs don't carry over.
  return <WorkflowDetail key={workflowId} workflowId={workflowId} />;
}

function WorkflowDetail({ workflowId }: { workflowId: string }) {
  const navigate = useNavigate();
  const info = useServerInfo();
  const automationsEnabled = useAutomationsEnabled();
  const now = useNow();
  const { data: workflow, isLoading, isError, error, refetch } = useWorkflow(workflowId);
  const runs = useWorkflowRuns(workflowId);
  const [deleteOpen, setDeleteOpen] = useState(false);
  // The request stays set while its dialog closes, as on the Workflows page.
  const [sessionRequest, setSessionRequest] = useState<WorkflowSessionRequest | null>(null);
  const [sessionOpen, setSessionOpen] = useState(false);
  const [automationOpen, setAutomationOpen] = useState(false);
  const [shareOpen, setShareOpen] = useState(false);
  const cloneWorkflow = useCloneWorkflow();
  const [plannerOpen, setPlannerOpen] = useState<boolean | null>(null);
  const [plannerExpanded, setPlannerExpanded] = useState(false);
  // Non-zero while the open planning chat flashes; each press restarts it.
  const [plannerFlash, setPlannerFlash] = useState(0);
  // The proposal whose description the user chose over the current one; each is reviewed anew.
  const [acceptedProposalId, setAcceptedProposalId] = useState<string | null>(null);
  // The step whose editor is open, as clicked on the plan's graph; it stays open with what
  // the user typed if a new proposal or save drops the step.
  const [openedStep, setOpenedStep] = useState<{
    step: WorkflowStep;
    number: number;
    total: number;
  } | null>(null);
  // Step comments the planning chat hasn't sent yet, oldest first.
  const [stepComments, setStepComments] = useState<readonly PlanningChatComment[]>([]);
  const nextStepCommentId = useRef(0);
  const dropSentComments = useCallback((ids: readonly number[]) => {
    setStepComments((pending) => pending.filter((comment) => !ids.includes(comment.id)));
  }, []);
  // Someone it is shared with only reads it, and its planning chat is its owner's.
  const isViewer = workflow?.viewer_role === "viewer";
  const showPlanner = !isViewer && (plannerOpen ?? workflow?.is_draft ?? false);
  const isMobile = useIsMobileViewport();
  const { session: planningSession, error: planningSessionError } = useSession(
    isViewer ? undefined : workflow?.planning_session_id,
  );
  // Known archived or deleted; a session still loading may yet open.
  const planningSessionGone =
    !!planningSession?.archived ||
    (planningSessionError instanceof ApiError && planningSessionError.status === 404);
  const canReadProposal = !!planningSession && !planningSessionGone;
  const journal = useSessionJournal(
    canReadProposal ? planningSession.id : undefined,
    canReadProposal,
  );
  // The proposal the description was saved from or kept over; the server places one outside
  // the loaded pages.
  const source = workflow?.description_source ?? undefined;
  const savedFrom = source ? journal.entries.find((entry) => entry.id === source) : undefined;
  const sourcePosition = useJournalEntryPosition(
    canReadProposal && !savedFrom ? planningSession.id : undefined,
    source,
  );
  const savePlan = useSaveWorkflowPlan(workflowId);
  // A step's own save, so its errors stay in its editor rather than under Save plan.
  const saveStep = useSaveWorkflowPlan(workflowId);
  // Sets the proposal aside without resending steps, which could undo edits made elsewhere.
  const setStepProposalAside = useSaveWorkflowDescription(workflowId);
  useEffect(() => {
    if (plannerFlash === 0) return;
    const timer = setTimeout(() => setPlannerFlash(0), PLANNING_CHAT_FLASH_MS);
    return () => clearTimeout(timer);
  }, [plannerFlash]);

  if (isLoading) {
    return (
      <PageScroll contentClassName="px-6" data-testid="workflow-detail-loading">
        <div className="flex items-center gap-2 py-12 text-sm text-muted-foreground">
          <Loader2Icon className="size-4 animate-spin" />
          Loading workflow…
        </div>
      </PageScroll>
    );
  }

  // A failed request can be retried; only a 404 means the workflow is gone.
  if (isError && !(error instanceof WorkflowNotFoundError)) {
    return (
      <PageScroll contentClassName="px-6" data-testid="workflow-detail-load-error">
        <BackLink />
        <div className="flex flex-col items-start gap-2 py-12">
          <p className="text-sm font-medium">Couldn’t load this workflow.</p>
          <Button variant="outline" size="sm" onClick={() => void refetch()}>
            Try again
          </Button>
        </div>
      </PageScroll>
    );
  }

  if (isError || !workflow) {
    return (
      <PageScroll contentClassName="px-6" data-testid="workflow-detail-not-found">
        <BackLink />
        <div className="flex flex-col items-start gap-2 py-12">
          <p className="text-sm font-medium">This workflow couldn’t be found.</p>
          <p className="text-sm text-muted-foreground">
            It may have been deleted, or the link is out of date.
          </p>
        </div>
      </PageScroll>
    );
  }

  const summary = { id: workflow.id, name: workflow.name, description: workflow.description };
  const runList = runs.data?.pages.flatMap((page) => page.runs) ?? [];
  const proposal = canReadProposal ? currentPlan(journal.entries) : null;
  const proposedSteps = proposal ? planSteps(proposal) : null;
  // Where the description's source sits in this journal: null when it came from another
  // planning chat, undefined until the server places it, which offers no description meanwhile.
  const sourceAt = savedFrom ? savedFrom.position : sourcePosition.data;
  // Only a proposal newer than that source, or else than the workflow's last write in whole
  // seconds (a tie keeps the description), offers its description, so an edit made since stands.
  const proposalIsNewer =
    proposal !== null &&
    (!source || sourceAt === null
      ? proposal.created_at > (workflow.updated_at ?? 0)
      : sourceAt !== undefined && proposal.position > sourceAt);
  const proposedDescription = proposalIsNewer ? planDescription(proposal) : null;
  // A different description is only offered: Save plan keeps the current one unless accepted.
  const newDescription =
    proposedSteps?.length && proposedDescription !== workflow.description
      ? proposedDescription
      : null;
  const proposedChosen = newDescription !== null && acceptedProposalId === proposal?.id;
  // A proposal at or before the description's source was saved or set aside, e.g. by a step
  // edited here since, so it no longer offers its steps.
  const proposalSetAside =
    proposal !== null &&
    !!source &&
    sourceAt !== null &&
    sourceAt !== undefined &&
    proposal.position <= sourceAt;
  const stepSignature = (steps: typeof workflow.steps) =>
    JSON.stringify(
      steps.map(({ id, name, goal, depends_on }) => [id, name, goal ?? null, depends_on]),
    );
  const proposedStepsDiffer =
    !!proposedSteps?.length && stepSignature(proposedSteps) !== stepSignature(workflow.steps);
  const hasChanges =
    !!proposedSteps?.length &&
    !proposalSetAside &&
    (proposedStepsDiffer || newDescription !== null);
  // The graph shows a pending proposal in place of the saved steps.
  const shownSteps = hasChanges && proposedSteps ? proposedSteps : workflow.steps;
  const openStepIndex = openedStep
    ? shownSteps.findIndex((step) => step.id === openedStep.step.id)
    : -1;
  const openStep = openStepIndex === -1 ? openedStep?.step : shownSteps[openStepIndex];
  const openStepPosition =
    openStepIndex === -1
      ? { number: openedStep?.number ?? 0, total: openedStep?.total ?? 0 }
      : { number: openStepIndex + 1, total: shownSteps.length };
  // Until the proposal is read, a step's save couldn't set it aside.
  const proposalUnknown =
    !!workflow.planning_session_id &&
    !planningSessionGone &&
    (!planningSession || journal.isLoading || !!journal.error);
  const stepEditDisabledReason = (stepId: string) => {
    if (hasChanges) return UNSAVED_PROPOSAL_REASON;
    if (proposalUnknown) {
      return planningSessionError || journal.error
        ? PROPOSAL_UNREADABLE_REASON
        : PROPOSAL_LOADING_REASON;
    }
    // Such a server omits the field, and can't record the proposal a step's save sets aside.
    if (proposal && workflow.description_source === undefined) return SERVER_TOO_OLD_REASON;
    if (!workflow.steps.some((step) => step.id === stepId)) return STEP_REMOVED_REASON;
    return undefined;
  };
  const isDraft = workflow.is_draft ?? workflow.steps.length === 0;
  const canRun = !isDraft && !hasChanges;
  const canShare = !isViewer && workflowSharingAvailable(info);
  const shareDisabledReason = isSharingOff(info)
    ? SHARING_OFF_REASON
    : workflow.shareable === false
      ? UNSHAREABLE_WORKFLOW_MESSAGE
      : undefined;
  const clone = () =>
    cloneWorkflow.mutate(workflow.id, {
      onSuccess: (copy) => navigate(`/workflows/${copy.id}`),
      onError: (cloneError) => showToast(`Couldn’t clone workflow. ${cloneError.message}`),
    });
  // Expanded, the planner covers the page, which keeps its width underneath so
  // it doesn't reflow; `invisible` keeps its scroll position and tab order out.
  const plannerFillsPage = showPlanner && !isMobile && plannerExpanded;
  // Every close path resets expansion, including the phone sheet after the window
  // narrows, so the planner reopens beside the page.
  const closePlanner = () => {
    setPlannerOpen(false);
    setPlannerExpanded(false);
    setStepComments([]);
  };
  // Opens the planning chat ready to type, or flashes it when it's already open.
  const openPlanner = () => {
    if (showPlanner) setPlannerFlash((count) => count + 1);
    setPlannerOpen(true);
    // A session still loading keeps the request until its composer mounts.
    const sessionId = workflow.planning_session_id;
    if (sessionId && !planningSessionGone) useChatStore.getState().requestSideChatFocus(sessionId);
  };
  // Saves one step's name and description over the latest saved steps, keeping its ID and
  // dependencies. The planning chat's current proposal is set aside with it, so the proposal
  // doesn't undo the edit.
  const saveOneStep = async (opened: WorkflowStep, edit: WorkflowStepEdit) => {
    // Edits made elsewhere since the page loaded stay; one to this step stops the save.
    const latest = (await refetch({ throwOnError: true })).data ?? workflow;
    const current = latest.steps.find((step) => step.id === opened.id);
    if (!current) throw new Error(STEP_REMOVED_ELSEWHERE_MESSAGE);
    if (current.name !== opened.name || (current.goal ?? null) !== (opened.goal ?? null)) {
      throw new Error(STEP_CHANGED_ELSEWHERE_MESSAGE);
    }
    const steps = latest.steps.map((step) =>
      step.id === opened.id ? { ...step, name: edit.name, goal: edit.goal } : step,
    );
    const setAsideId = proposal && !proposalSetAside ? proposal.id : undefined;
    const setAside = (description: string) =>
      setAsideId
        ? { description, expected_description: description, description_source: setAsideId }
        : {};
    let saved = await saveStep.mutateAsync({ steps, ...setAside(latest.description) });
    // A description changed elsewhere meanwhile is kept, without setting the proposal aside.
    if (setAsideId && saved.description_source !== setAsideId) {
      try {
        saved = await setStepProposalAside.mutateAsync({
          description: saved.description,
          expected_description: saved.description,
          description_source: setAsideId,
        });
      } catch {
        // The step is saved either way; the warning below covers the proposal.
      }
    }
    showToast(
      setAsideId && saved.description_source !== setAsideId
        ? STEP_SAVED_PROPOSAL_KEPT_MESSAGE
        : "Step saved",
    );
  };
  // Queues the comment for the planning chat, which adds it to its draft or first request.
  const commentOnStep = (step: { id: string; name: string }, number: number, comment: string) => {
    const message = stepCommentMessage({
      step,
      number,
      comment,
      revises: hasChanges ? "proposal" : "saved",
    });
    const id = nextStepCommentId.current++;
    setStepComments((pending) => [...pending, { id, text: message }]);
    if (showPlanner) setPlannerFlash((count) => count + 1);
    setPlannerOpen(true);
  };

  return (
    <div className="relative flex h-full min-h-0 flex-1 overflow-hidden">
      <PageScroll
        className={cn("min-w-0", plannerFillsPage && "invisible")}
        contentClassName="px-6"
        data-testid="workflow-detail-page"
      >
        <BackLink />

        <div className="mt-4 flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-0">
            <h1
              className="min-w-0 break-words text-2xl font-semibold"
              data-testid="workflow-detail-title"
            >
              {workflow.name}
            </h1>
            {isDraft && (
              <span className="mt-2 inline-flex rounded-full bg-muted px-2 py-0.5 text-xs font-medium text-muted-foreground">
                Draft
              </span>
            )}
            {isViewer && (
              <p className="mt-1 text-sm text-muted-foreground" data-testid="workflow-detail-owner">
                Shared by {workflow.owner_display_name ?? "another user"}
              </p>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {isViewer ? (
              <DisabledActionTooltip reason={OWNER_ONLY_REASONS.edit} label="Edit plan with agent">
                <Button
                  variant="ghost"
                  size="icon-sm"
                  aria-label="Edit plan with agent"
                  data-testid="workflow-detail-edit"
                  disabled
                >
                  <PencilIcon className="size-4" />
                </Button>
              </DisabledActionTooltip>
            ) : (
              <KeyboardShortcutTooltip label="Edit plan with agent">
                <Button
                  variant="ghost"
                  size="icon-sm"
                  aria-label="Edit plan with agent"
                  data-testid="workflow-detail-edit"
                  onClick={openPlanner}
                >
                  <PencilIcon className="size-4" />
                </Button>
              </KeyboardShortcutTooltip>
            )}
            <DisabledActionTooltip
              reason={isViewer ? OWNER_ONLY_REASONS.delete : undefined}
              label="Delete workflow"
            >
              <Button
                variant="ghost"
                size="icon-sm"
                aria-label="Delete workflow"
                data-testid="workflow-detail-delete"
                disabled={isViewer}
                onClick={() => setDeleteOpen(true)}
              >
                <Trash2Icon className="size-4" />
              </Button>
            </DisabledActionTooltip>
            {(isViewer || canShare) && (
              <DisabledActionTooltip
                reason={isViewer ? OWNER_ONLY_REASONS.share : shareDisabledReason}
                label="Share workflow"
              >
                <Button
                  variant="ghost"
                  size="icon-sm"
                  aria-label="Share workflow"
                  data-testid="workflow-detail-share"
                  disabled={isViewer || shareDisabledReason !== undefined}
                  onClick={() => setShareOpen(true)}
                >
                  <ShareIcon className="size-4" />
                </Button>
              </DisabledActionTooltip>
            )}
            <Button
              variant="outline"
              data-testid="workflow-detail-clone"
              disabled={cloneWorkflow.isPending}
              loading={cloneWorkflow.isPending}
              onClick={clone}
            >
              <CopyIcon className="size-4" />
              Clone
            </Button>
            {automationsEnabled && !isViewer && (
              <Button
                variant="outline"
                data-testid="workflow-detail-create-automation"
                disabled={!canRun}
                onClick={() => setAutomationOpen(true)}
              >
                <ClockIcon className="size-4" />
                Create automation
              </Button>
            )}
            <Button
              data-testid="workflow-detail-run"
              disabled={!canRun}
              onClick={() => {
                setSessionRequest({ kind: "run", workflow: summary });
                setSessionOpen(true);
              }}
            >
              <PlayIcon className="size-4" />
              Run
            </Button>
          </div>
        </div>
        <WorkflowDescription
          workflowId={workflow.id}
          text={workflow.description}
          proposed={newDescription}
          choice={proposedChosen ? "proposed" : "current"}
          onChoiceChange={(choice) =>
            setAcceptedProposalId(choice === "proposed" ? (proposal?.id ?? null) : null)
          }
          readOnly={isViewer}
          // Clearing the source would bring back a proposal a step edit set aside.
          keepSource={proposalSetAside && proposedStepsDiffer ? source : undefined}
        />

        <section className="mt-6">
          <div className="mb-3 flex items-center justify-between gap-3">
            <div>
              <h2 className="text-sm font-medium text-muted-foreground">Plan</h2>
              {(hasChanges || !isDraft) && (
                <p className="text-xs text-muted-foreground" role="status">
                  {hasChanges ? "Unsaved changes" : "Saved plan"}
                </p>
              )}
            </div>
            {hasChanges && (
              <Button
                size="sm"
                disabled={savePlan.isPending}
                loading={savePlan.isPending}
                onClick={() => {
                  if (!proposal || !proposedSteps) return;
                  setPlannerOpen(showPlanner);
                  // Keeping the current description still records the proposal, so it isn't
                  // offered again. The server keeps a description another client saved since.
                  const kept = newDescription !== null && !proposedChosen;
                  const description =
                    proposedDescription === null
                      ? {}
                      : {
                          description: kept ? workflow.description : proposedDescription,
                          expected_description: workflow.description,
                          description_source: proposal.id,
                        };
                  savePlan.mutate(
                    { steps: proposedSteps, ...description },
                    { onSuccess: () => showToast("Plan saved") },
                  );
                }}
              >
                <SaveIcon className="size-4" /> Save plan
              </Button>
            )}
          </div>
          {savePlan.isError && (
            <p role="alert" className="mb-3 text-sm text-destructive">
              Couldn’t save the plan. {savePlan.error.message}
            </p>
          )}
          {canReadProposal && journal.error && (
            <div role="alert" className="mb-3 flex items-center gap-2 text-sm text-destructive">
              <span>Couldn’t load the latest proposal.</span>
              <Button variant="outline" size="sm" onClick={journal.retry}>
                Retry
              </Button>
            </div>
          )}
          {shownSteps.length > 0 ? (
            <WorkflowStepsGraph
              steps={shownSteps}
              title={workflow.name}
              onStepClick={
                isViewer
                  ? undefined
                  : (stepId) => {
                      const index = shownSteps.findIndex((step) => step.id === stepId);
                      if (index === -1) return;
                      setOpenedStep({
                        step: shownSteps[index]!,
                        number: index + 1,
                        total: shownSteps.length,
                      });
                    }
              }
            />
          ) : (
            <div className="flex flex-col items-center gap-2 rounded-xl border border-dashed border-border bg-card px-6 py-16 text-center">
              <WorkflowIcon className="size-8 text-muted-foreground/50" />
              <p className="text-ui font-medium">No plan yet</p>
              {isViewer ? (
                <p className="max-w-sm text-sm text-muted-foreground">
                  Its owner hasn’t saved a plan yet.
                </p>
              ) : (
                <p className="max-w-sm text-sm text-muted-foreground">
                  Describe the workflow to an agent.
                  <br />
                  Your proposed steps will appear here.
                </p>
              )}
              {!showPlanner && !isViewer && (
                <Button variant="outline" size="sm" onClick={openPlanner}>
                  Create plan
                </Button>
              )}
            </div>
          )}
        </section>

        {automationsEnabled && !isDraft && !isViewer && (
          <WorkflowAutomations workflowId={workflowId} now={now} />
        )}

        {!isDraft && (
          <>
            <hr className="my-6 border-border" />

            <h2 className="mb-2 text-sm font-medium text-muted-foreground">Runs</h2>
            {runs.isLoading ? (
              <div className="flex items-center gap-2 py-6 text-sm text-muted-foreground">
                <Loader2Icon className="size-4 animate-spin" />
                Loading runs…
              </div>
            ) : runs.isError ? (
              <p className="pb-2 text-sm text-muted-foreground" data-testid="workflow-runs-error">
                Couldn’t load runs.
              </p>
            ) : runList.length === 0 && !runs.hasNextPage ? (
              <p className="pb-2 text-sm text-muted-foreground" data-testid="workflow-runs-empty">
                No runs yet.
              </p>
            ) : (
              <>
                <ul className="flex flex-col gap-1" data-testid="workflow-runs">
                  {runList.map((run) => (
                    <WorkflowRunRow
                      key={run.id}
                      run={run}
                      now={now}
                      workflowId={workflowId}
                      workflowName={workflow.name}
                    />
                  ))}
                </ul>
                {runs.hasNextPage && (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="mt-2"
                    data-testid="workflow-runs-more"
                    disabled={runs.isFetchingNextPage}
                    onClick={() => void runs.fetchNextPage()}
                  >
                    {runs.isFetchingNextPage ? "Loading…" : "Load more"}
                  </Button>
                )}
              </>
            )}
          </>
        )}

        {openStep && !isViewer && (
          <WorkflowStepDialog
            key={openStep.id}
            step={openStep}
            number={openStepPosition.number}
            total={openStepPosition.total}
            editDisabledReason={stepEditDisabledReason(openStep.id)}
            onClose={() => setOpenedStep(null)}
            onSave={(edit) => saveOneStep(openedStep?.step ?? openStep, edit)}
            onComment={(comment) => commentOnStep(openStep, openStepPosition.number, comment)}
          />
        )}
        {deleteOpen && (
          <DeleteWorkflowDialog
            workflow={workflow}
            onClose={() => setDeleteOpen(false)}
            onDeleted={() => navigate("/workflows")}
          />
        )}
        <WorkflowSessionDialog
          request={sessionRequest}
          open={sessionOpen}
          onOpenChange={setSessionOpen}
        />
        {canShare && shareDisabledReason === undefined && (
          <PermissionsModal workflow={workflow} open={shareOpen} onOpenChange={setShareOpen} />
        )}
        <CreateScheduledTaskDialog
          open={automationsEnabled && automationOpen}
          onOpenChange={setAutomationOpen}
          initialName={workflow.name}
          lockedWorkflow={summary}
          onCreated={(task) => {
            showToast("Automation created");
            navigate(automationPagePath(info, task));
          }}
        />
      </PageScroll>
      {showPlanner &&
        (isMobile ? (
          <Dialog
            open
            onOpenChange={(open) => {
              if (!open) closePlanner();
            }}
          >
            <DialogContent
              showCloseButton={false}
              aria-describedby={undefined}
              className="flex h-[90dvh] flex-col gap-0 overflow-hidden p-0"
            >
              <DialogTitle className="sr-only">
                {workflow.steps.length > 0 ? "Edit plan" : "Create plan"}
              </DialogTitle>
              <WorkflowPlanningChat
                workflow={workflow}
                comments={stepComments}
                onCommentsSent={dropSentComments}
                onClose={closePlanner}
              />
            </DialogContent>
          </Dialog>
        ) : (
          // The aside keeps its width in the row while its panel covers the page.
          <aside aria-label="Workflow planning chat" className="w-[42%] min-w-96 max-w-xl shrink-0">
            <div
              data-testid="workflow-planner-panel"
              className={cn(
                "bg-background pt-[calc(var(--omnigent-header-height)+var(--omnigent-inset-top))] pb-[var(--omnigent-inset-bottom)]",
                plannerFillsPage ? "absolute inset-0" : "h-full border-l border-border",
              )}
            >
              <div className="relative h-full">
                <WorkflowPlanningChat
                  workflow={workflow}
                  comments={stepComments}
                  onCommentsSent={dropSentComments}
                  expanded={plannerFillsPage}
                  onExpandedChange={setPlannerExpanded}
                  onClose={closePlanner}
                />
                {plannerFlash > 0 && (
                  <span
                    key={plannerFlash}
                    aria-hidden="true"
                    data-testid="workflow-planning-chat-flash"
                    className="pointer-events-none absolute inset-1 z-10 animate-user-msg-flash"
                  />
                )}
              </div>
            </div>
          </aside>
        ))}
    </div>
  );
}

type DescriptionChoice = "current" | "proposed";

/**
 * The description, in a section like an automation's prompt: three lines and
 * an ellipsis, with a chevron to show the rest when there is more. Its pencil
 * edits it in place, like a pull request's description. A proposal that would
 * change it is shown beside it, to keep the current one or use the proposal's.
 */
function WorkflowDescription({
  workflowId,
  text,
  proposed,
  choice,
  onChoiceChange,
  readOnly = false,
  keepSource,
}: {
  workflowId: string;
  text: string;
  /** A newer proposal's different description, or null. */
  proposed: string | null;
  /** The description Save plan applies while *proposed* is offered. */
  choice: DescriptionChoice;
  onChoiceChange: (choice: DescriptionChoice) => void;
  /** For someone the workflow is shared with: no pencil. */
  readOnly?: boolean;
  /** The source of a description whose proposal is set aside; a save keeps it set aside. */
  keepSource?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const [clamped, setClamped] = useState(false);
  // The text being edited, and the one the editor opened with; null while the description is shown.
  const [draft, setDraft] = useState<string | null>(null);
  const [draftStart, setDraftStart] = useState("");
  const editing = draft !== null;
  // Both descriptions show in full while one is chosen.
  const reviewing = proposed !== null;
  const bodyRef = useRef<HTMLParagraphElement>(null);
  const editorRef = useRef<HTMLFormElement>(null);
  const headingId = useId();
  const errorId = useId();
  const update = useSaveWorkflowDescription(workflowId);

  // Whether three lines cut the text off, measured again as the page resizes.
  useLayoutEffect(() => {
    const body = bodyRef.current;
    if (!body || expanded) return;
    const measure = () => setClamped(body.scrollHeight > body.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(body);
    return () => observer.disconnect();
  }, [text, expanded, editing, reviewing]);

  // The editor opens ready to continue the text, with the caret after it.
  useEffect(() => {
    const input = editorRef.current?.querySelector("textarea");
    if (!editing || !input) return;
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }, [editing]);

  // Saving disables the editor, which drops its focus; a failed save hands it back.
  useEffect(() => {
    if (update.isError) editorRef.current?.querySelector("textarea")?.focus();
  }, [update.isError]);

  const close = () => {
    setDraft(null);
    update.reset();
  };
  const save = () => {
    if (draft === null) return;
    const next = draft.trim();
    // The shortcut follows the Save button: a workflow needs a description.
    if (!next) return;
    // Either offered wording, unedited, is a choice for Save plan rather than a write.
    if (next === text || (reviewing && next === proposed)) {
      if (reviewing) onChoiceChange(next === text ? "current" : "proposed");
      close();
      return;
    }
    update.mutate({ description: next, description_source: keepSource }, { onSuccess: close });
  };
  const cancel = () => {
    const changed = draft !== null && draft.trim() !== draftStart.trim();
    if (changed && !window.confirm("Discard your description changes?")) return;
    close();
  };
  // The editor starts from the chosen description.
  const edit = () => {
    const start = choice === "proposed" && proposed !== null ? proposed : text;
    setDraftStart(start);
    setDraft(start);
  };

  return (
    <section className="mt-6">
      <div className="mb-2 flex items-center gap-1">
        <h2 id={headingId} className="text-sm font-medium text-muted-foreground">
          {!editing && !reviewing && (clamped || expanded) ? (
            <button
              type="button"
              aria-expanded={expanded}
              data-testid="workflow-detail-description-toggle"
              onClick={() => setExpanded(!expanded)}
              className="flex cursor-pointer items-center gap-1 rounded-sm text-left transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <ChevronDownIcon
                aria-hidden="true"
                className={cn("size-4 transition-transform", !expanded && "-rotate-90")}
              />
              Description
            </button>
          ) : (
            "Description"
          )}
        </h2>
        {!editing && !readOnly && (
          <KeyboardShortcutTooltip label="Edit description">
            <Button
              variant="ghost"
              size="icon-xs"
              aria-label="Edit description"
              className="-my-0.5 text-muted-foreground"
              onClick={edit}
            >
              <PencilIcon aria-hidden="true" className="size-3" />
            </Button>
          </KeyboardShortcutTooltip>
        )}
      </div>
      {editing ? (
        <form
          ref={editorRef}
          className="flex flex-col gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            save();
          }}
        >
          <Textarea
            aria-label="Workflow description"
            aria-invalid={update.isError || undefined}
            aria-describedby={update.isError ? errorId : undefined}
            value={draft}
            maxLength={2000}
            rows={4}
            disabled={update.isPending}
            onChange={(event) => setDraft(event.currentTarget.value)}
            onKeyDown={(event) => {
              // These keys end an IME composition first; leave them to the IME.
              if (isImeCompositionKeyEvent(event)) return;
              if (event.key === "Escape") {
                event.preventDefault();
                cancel();
              } else if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
                event.preventDefault();
                save();
              }
            }}
            className="min-h-24 resize-y text-sm"
          />
          {update.isError && (
            <p id={errorId} role="alert" className="text-sm text-destructive">
              Couldn’t save the description. {update.error.message}
            </p>
          )}
          <div className="flex items-center gap-2">
            <Button
              type="submit"
              size="sm"
              loading={update.isPending}
              disabled={update.isPending || !draft.trim()}
            >
              Save
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={update.isPending}
              onClick={cancel}
            >
              Cancel
            </Button>
          </div>
        </form>
      ) : reviewing ? (
        <CardRadioGroup<DescriptionChoice>
          labelledBy={headingId}
          value={choice}
          onSelect={onChoiceChange}
          className="grid gap-3 sm:grid-cols-2"
          cardClassName="gap-1 p-3 text-left"
          items={[
            {
              value: "current",
              testId: "workflow-detail-keep-description",
              body: (
                <DescriptionOption
                  label="Keep current"
                  text={text}
                  testId="workflow-detail-description"
                />
              ),
            },
            {
              value: "proposed",
              testId: "workflow-detail-use-proposed-description",
              body: (
                <DescriptionOption
                  label="Use proposed"
                  text={proposed}
                  testId="workflow-detail-proposed-description"
                />
              ),
            },
          ]}
        />
      ) : (
        <p
          ref={bodyRef}
          className={cn(
            "whitespace-pre-wrap wrap-anywhere text-sm text-foreground/90",
            !expanded && "line-clamp-3",
          )}
          data-testid="workflow-detail-description"
        >
          {text}
        </p>
      )}
    </section>
  );
}

/** One description to choose from, inside its radio card. */
function DescriptionOption({
  label,
  text,
  testId,
}: {
  label: string;
  text: string;
  testId: string;
}) {
  return (
    <>
      {/* Clear of the card's check mark. */}
      <span className="pr-6 text-xs font-medium text-muted-foreground">{label}</span>
      <span
        className="whitespace-pre-wrap wrap-anywhere text-sm text-foreground/90"
        data-testid={testId}
      >
        {text}
      </span>
    </>
  );
}

function BackLink() {
  return (
    <Link
      to="/workflows"
      data-testid="workflow-detail-back"
      className="inline-flex items-center gap-1 text-sm text-muted-foreground transition-colors hover:text-foreground"
    >
      <ChevronLeftIcon className="size-4" />
      Workflows
    </Link>
  );
}
