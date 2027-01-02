import { useQueryClient } from "@tanstack/react-query";
import { createProject as apiCreateProject, projectAfterCreateConflict } from "@/lib/projectsApi";
import { useId, useState } from "react";
import { ChevronDownIcon, WorkflowIcon } from "lucide-react";

import {
  SessionStartField,
  SessionStartFields,
  useSessionStart,
} from "@/components/sessionStart/SessionStartFields";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import { type ProjectSummary, useProjects } from "@/hooks/useConversations";
import type { SavedWorkflow } from "@/hooks/useSavedWorkflows";
import type { WorkflowDetail } from "@/hooks/useWorkflow";
import { useNavigate } from "@/lib/routing";
import type { Session } from "@/lib/types";
import {
  REVIEW_PLAN_FIRST,
  createWorkflowPrompt,
  editWorkflowPlanPrompt,
  runSavedWorkflowPrompt,
} from "@/lib/workflow";
import { ProjectPicker, ProjectRowIcon } from "@/shell/ProjectPicker";

/** What the session is for: running a workflow, planning one, or editing its plan. */
export type WorkflowSessionRequest =
  | { kind: "run"; workflow: SavedWorkflow }
  | { kind: "plan"; workflow: WorkflowDetail }
  | { kind: "create"; name: string; description: string };

export interface WorkflowSessionDialogProps {
  /** Keep it set while the dialog closes so the content doesn't blank. */
  request: WorkflowSessionRequest | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

/**
 * Start a session for a workflow, to run a saved one ("Run workflow") or have
 * the agent draft a new one ("New workflow"): pick where it runs (a connected
 * host and directory, or a new sandbox and its repositories) and its agent,
 * add instructions for the run or check the draft's first message, and start
 * it. Laid out like the Clone session dialog, whose host label and model,
 * effort and permission fields it reuses.
 */
export function WorkflowSessionDialog({ request, open, onOpenChange }: WorkflowSessionDialogProps) {
  const name = request?.kind === "create" ? request.name : request?.workflow.name;
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        data-testid="workflow-session-dialog"
        className="flex max-h-[85vh] flex-col gap-4 sm:max-w-lg"
      >
        <DialogHeader className="shrink-0">
          <DialogTitle className="flex items-center gap-2">
            <WorkflowIcon className="size-4" />
            <span>{request?.kind === "create" ? "New workflow" : "Run workflow"}</span>
          </DialogTitle>
          <DialogDescription>
            {request?.kind === "create"
              ? `Starts a session where the agent drafts “${name}” with you.`
              : `Starts a session that runs “${name}”.`}
          </DialogDescription>
        </DialogHeader>
        {request && (
          <WorkflowSessionForm
            key={request.kind === "create" ? `create:${request.name}` : request.workflow.id}
            request={request}
            onClose={() => onOpenChange(false)}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}

/** Each saved workflow's runs remember their own choices; New workflow has one set. */
function choicesScope(request: WorkflowSessionRequest): string {
  return request.kind === "run" ? `run:${request.workflow.id}` : "create";
}

export function WorkflowSessionForm({
  request,
  onClose,
  onStarted,
}: {
  request: WorkflowSessionRequest;
  onClose: () => void;
  /** Embed the real session instead of navigating to its full chat page. */
  onStarted?: (session: Session, initialPrompt: string | null) => Promise<void>;
}) {
  const navigate = useNavigate();
  const projectFieldId = useId();
  const instructionsId = useId();
  const reviewId = useId();
  // Analytics ids, per flow.
  const flow = request.kind === "run" ? "run" : "new";
  // This scope's last choices, read once as the dialog opens.
  const scope = choicesScope(request);
  const start = useSessionStart(scope);
  const { choices } = start;
  const {
    data: projects = [],
    isSuccess: projectsLoaded,
    isError: projectsFailed,
  } = useProjects({ enabled: request.kind === "run" });
  // Undefined restores the last run's project; null explicitly chooses none.
  const queryClient = useQueryClient();
  const [pickedProject, setPickedProject] = useState<
    (Pick<ProjectSummary, "name" | "icon"> & { id?: string }) | null
  >();
  const project =
    pickedProject === undefined
      ? (projects.find((p) => choices.projectId !== null && p.id === choices.projectId) ?? null)
      : pickedProject?.id
        ? (projects.find((p) => p.id === pickedProject.id) ?? pickedProject)
        : pickedProject;
  const projectUnresolved =
    request.kind === "run" &&
    pickedProject === undefined &&
    choices.projectId !== null &&
    project === null &&
    !projectsLoaded;

  // A run's optional additional instructions, which follow its run request; or
  // the whole first message of the session that drafts a workflow.
  const [instructions, setInstructions] = useState(() =>
    request.kind === "run"
      ? ""
      : request.kind === "plan"
        ? editWorkflowPlanPrompt(request.workflow)
        : createWorkflowPrompt(request.name, request.description),
  );
  // A saved workflow runs without a plan review unless asked.
  const [reviewPlanFirst, setReviewPlanFirst] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Retrying a failed workflow link reuses the session that was already launched.
  const [launched, setLaunched] = useState<{ session: Session; prompt: string | null } | null>(
    null,
  );
  const canRun =
    !submitting &&
    (launched !== null ||
      (start.ready &&
        !projectUnresolved &&
        (request.kind === "run" || instructions.trim() !== "")));

  async function run() {
    if (!canRun) return;
    setSubmitting(true);
    setError(null);
    const text =
      request.kind === "run"
        ? [
            runSavedWorkflowPrompt(request.workflow, instructions),
            ...(reviewPlanFirst ? [REVIEW_PLAN_FIRST] : []),
          ].join("\n\n")
        : instructions.trim();
    try {
      if (launched && onStarted) {
        await onStarted(launched.session, launched.prompt);
        return;
      }
      let projectId = request.kind === "run" ? project?.id : undefined;
      if (request.kind === "run" && project && projectId === undefined) {
        const created = await apiCreateProject(project.name).catch((creationError: unknown) =>
          projectAfterCreateConflict(project.name, creationError),
        );
        projectId = created.id;
        setPickedProject({ ...project, id: created.id });
        void queryClient.invalidateQueries({ queryKey: ["projects"] });
      }
      const started = await start.create({
        text,
        projectId,
        workflowId: request.kind === "run" ? request.workflow.id : undefined,
        // The drafting session is named for the workflow it creates.
        title:
          request.kind === "create"
            ? `Create workflow: ${request.name}`
            : request.kind === "plan"
              ? `Plan workflow: ${request.workflow.name}`
              : undefined,
        sendsTextOnOpen: !onStarted,
      });
      if (onStarted) {
        setLaunched(started);
        await onStarted(started.session, started.prompt);
      } else {
        onClose();
        navigate(`/c/${started.session.id}`);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn’t start the session. Try again.");
      setSubmitting(false);
    }
  }

  return (
    <>
      {/* The room keeps the scroll area from clipping the fields' focus rings. */}
      <div className="-mx-1 min-h-0 min-w-0 flex-1 overflow-y-auto px-1 pb-1">
        <fieldset
          disabled={submitting || launched !== null}
          className="flex min-w-0 flex-col gap-4"
        >
          {request.kind === "run" && (
            <SessionStartField label="Project (optional)" htmlFor={projectFieldId}>
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    id={projectFieldId}
                    type="button"
                    variant="outline"
                    className="w-full justify-start gap-2 text-sm"
                    disabled={submitting}
                    data-testid="workflow-session-project"
                    componentId="workflows.run.project"
                  >
                    <ProjectRowIcon icon={project?.icon} />
                    <span className="flex-1 truncate text-left">
                      {projectUnresolved
                        ? projectsFailed
                          ? "Project unavailable"
                          : "Loading…"
                        : (project?.name ?? "No project")}
                    </span>
                    <ChevronDownIcon className="size-4 text-muted-foreground" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start" className="min-w-56">
                  {projectUnresolved && (
                    <DropdownMenuItem onSelect={() => setPickedProject(null)}>
                      No project
                    </DropdownMenuItem>
                  )}
                  <ProjectPicker
                    currentProject={project?.name ?? null}
                    onCreate={(name) => setPickedProject({ name })}
                    onSelect={(name, projectId) =>
                      setPickedProject(
                        name
                          ? (projects.find((p) => p.name === name) ??
                              (projectId ? { id: projectId, name } : null))
                          : null,
                      )
                    }
                  />
                </DropdownMenuContent>
              </DropdownMenu>
            </SessionStartField>
          )}

          <SessionStartFields
            start={start}
            componentIdPrefix={`workflows.${flow}`}
            testIdPrefix="workflow-session"
            agentUnavailableText="The agent this workflow last used is no longer available. Choose another agent."
            repositoryPendingText="Add or clear the repository URL to run."
          />

          {request.kind !== "plan" && (
            <SessionStartField
              label={request.kind === "run" ? "Additional instructions" : "Instructions"}
              htmlFor={instructionsId}
            >
              <Textarea
                id={instructionsId}
                value={instructions}
                placeholder={
                  request.kind === "run"
                    ? "Optional. Instructions to customize the workflow."
                    : undefined
                }
                onChange={(event) => setInstructions(event.currentTarget.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) void run();
                }}
                rows={4}
                className="min-h-24 resize-y text-sm focus-visible:ring-0"
                data-testid="workflow-session-instructions"
                componentId={`workflows.${flow}.instructions`}
              />
            </SessionStartField>
          )}

          {request.kind === "run" && (
            <div className="space-y-1">
              <div className="flex items-center gap-2">
                <Checkbox
                  id={reviewId}
                  checked={reviewPlanFirst}
                  onCheckedChange={(checked) => setReviewPlanFirst(checked === true)}
                  data-testid="workflow-session-review-plan"
                  componentId="workflows.run.review_plan_first"
                />
                <label htmlFor={reviewId} className="cursor-pointer text-ui">
                  Review the plan before work starts
                </label>
              </div>
              <p className="pl-6 text-sm text-muted-foreground">
                The agent shows you its plan and waits for your approval.
              </p>
            </div>
          )}
        </fieldset>
      </div>

      {error !== null && (
        <p role="alert" className="text-sm text-destructive" data-testid="workflow-session-error">
          {error}
        </p>
      )}

      <DialogFooter className="shrink-0">
        <Button
          variant="ghost"
          onClick={onClose}
          disabled={submitting}
          componentId={`workflows.${flow}.cancel`}
        >
          Cancel
        </Button>
        <Button
          onClick={() => void run()}
          disabled={!canRun}
          loading={submitting}
          data-testid="workflow-session-submit"
          componentId={`workflows.${flow}.submit`}
        >
          {launched !== null
            ? "Retry"
            : request.kind === "run"
              ? "Run"
              : request.kind === "plan"
                ? "Start planning"
                : "Create"}
        </Button>
      </DialogFooter>
    </>
  );
}
