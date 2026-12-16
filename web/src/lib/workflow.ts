// The message that runs Omnigent's `workflow` skill from the "Run a workflow"
// dialog, in the session composer and on the new-session page.

import {
  decodeTriggerPrompt,
  splitTriggerPrompt,
  stripTriggerHeader,
} from "@/components/scheduled/triggerTemplates";
import { parseSavedWorkflowRun } from "@/lib/savedWorkflowRun";
import type { WorkflowStep } from "@/lib/workflowGraphLayout";

/** The framework skill that plans and runs a workflow (`/workflow <description>`). */
export const WORKFLOW_SKILL = "workflow";

/**
 * Added to the workflow message when the user reviews the plan before work starts. The
 * workflow skill places that review before executing the proposed work.
 */
export const REVIEW_PLAN_FIRST = "Let me review the plan before you start the work.";

/** Whether a skill list offers the workflow skill, so the composer can offer "Run a workflow". */
export function offersWorkflow(skills: readonly { name: string }[]): boolean {
  return skills.some((skill) => skill.name === WORKFLOW_SKILL);
}

/**
 * The message that runs the workflow skill for *description*.
 *
 * @param skillPrefix The harness's skill prefix, `"/"` or `"$"` for Codex's own CLI.
 * @param description What the user wants done, e.g. `"Add a --json flag"`.
 * @param reviewPlanFirst Whether the user reviews the plan before the work starts.
 * @returns e.g. `"/workflow Add a --json flag"`, plus {@link REVIEW_PLAN_FIRST} as its own
 *   paragraph when *reviewPlanFirst* is set.
 */
export function workflowMessage(
  skillPrefix: string,
  description: string,
  reviewPlanFirst: boolean,
): string {
  const command = `${skillPrefix}${WORKFLOW_SKILL} ${description.trim()}`;
  return reviewPlanFirst ? `${command}\n\n${REVIEW_PLAN_FIRST}` : command;
}

/** The framework skill that saves a session's plan as a reusable workflow. */
export const SAVE_WORKFLOW_SKILL = "save-workflow";

/** Hide workflow commands when the server has disabled their tools and APIs. */
export function filterWorkflowSkills<T extends { name: string }>(
  skills: readonly T[],
  enabled: boolean,
): readonly T[] {
  return enabled
    ? skills
    : skills.filter(({ name }) => name !== WORKFLOW_SKILL && name !== SAVE_WORKFLOW_SKILL);
}

/** Whether a skill list offers the save-workflow skill, so the Tasks tab can offer Save as workflow. */
export function offersSaveWorkflow(skills: readonly { name: string }[]): boolean {
  return skills.some((skill) => skill.name === SAVE_WORKFLOW_SKILL);
}

/**
 * The message that runs one of the user's saved workflows; the workflow skill
 * loads it by ID.
 *
 * @param skillPrefix The harness's skill prefix, `"/"` or `"$"` for Codex's own CLI.
 * @param workflow The saved workflow, e.g. `{ id: "0123…", name: "Triage flaky tests" }`.
 * @param details The specifics for this run, e.g. `"The upload tests"`; may be empty.
 * @param reviewPlanFirst Whether the user reviews the plan before the work starts.
 */
export function savedWorkflowMessage(
  skillPrefix: string,
  workflow: { id: string; name: string },
  details: string,
  reviewPlanFirst: boolean,
): string {
  const paragraphs = [`Run the saved workflow "${workflow.name}" (ID ${workflow.id}).`];
  if (details.trim()) paragraphs.push(details.trim());
  if (reviewPlanFirst) paragraphs.push(REVIEW_PLAN_FIRST);
  return `${skillPrefix}${WORKFLOW_SKILL} ${paragraphs.join("\n\n")}`;
}

/**
 * What a task's ⋯ menu asks of the agent: run a ready task, continue a stopped
 * one, go ahead with one waiting for you (`proceed`), or retry a failed one.
 */
export type TaskAction = "run" | "continue" | "proceed" | "retry";

const TASK_ACTION_VERBS: Record<Exclude<TaskAction, "proceed">, string> = {
  run: "Run",
  continue: "Continue",
  retry: "Retry",
};

const RESUME_WORKFLOW_WORK =
  "Resume or restart any previously stopped background tasks, subagents, and other Omnigent sessions needed for the remaining work. Tell each worker to resume or restart its own required tasks, agents, and sessions recursively. Check their current state first: reuse work that is still running, preserve completed results, and do not duplicate work. Retain a usable cancellation handle for every background command you start. Restore any monitoring needed to finish the workflow.";

/**
 * The message that asks the agent to run, continue, go ahead with or retry a
 * task, then go on with the rest of the plan rather than stop after that task.
 *
 * @param taskName The task's name, e.g. `"Review #6109"`.
 * @returns e.g. `Run the task "Share the review files", then go on with the rest of the plan.`
 */
export function taskActionMessage(action: TaskAction, taskName: string): string {
  const request =
    action === "proceed"
      ? `It's fine to continue the task "${taskName}". Mark it started and go ahead with it (or mark it done if its work is already done), then go on with the rest of the plan.`
      : `${TASK_ACTION_VERBS[action]} the task "${taskName}", then go on with the rest of the plan.`;
  return `${request}\n\n${RESUME_WORKFLOW_WORK}`;
}

/**
 * The message a plan's play button sends once the agent stopped with tasks
 * left: pick the plan back up and keep going, rather than do one task.
 *
 * @param planName The plan's name, e.g. `"Triage flaky tests"`, or null.
 * @returns e.g. `Continue the plan "Triage flaky tests" from where you left off, and work through the tasks that are left.`
 */
export function continuePlanMessage(planName: string | null): string {
  const plan = planName ? `the plan "${planName}"` : "the plan";
  return `Continue ${plan} from where you left off, and work through the tasks that are left.\n\n${RESUME_WORKFLOW_WORK}`;
}

const STOP_PLAN_INSTRUCTIONS =
  "Stop all background tasks, subagents, and other Omnigent sessions working on this workflow run. Tell each worker to stop its own background tasks, agents, and Omnigent sessions recursively, verify their shutdown, and report back before it stops. Cancel background commands through their original task/terminal handles and wait for their exit results. A missing handle or an empty process list in another sandbox is not proof of shutdown. Cancel this run's timers and queued follow-ups that could restart the work. Keep this main session available while you coordinate and verify that the work has stopped; report anything you could not stop or verify. Preserve completed results and record the worker/session IDs and what remains so the workflow can resume. Leave unfinished steps that were started as started, not done or failed. Do not ask for confirmation or resume the workflow until I explicitly tell you to continue.";

/** Keep the main agent available to stop delegated work and record how to resume it. */
export function stopPlanMessage(planName: string | null): string {
  const plan = planName ? `the plan "${planName}"` : "the plan";
  return `Stop ${plan} now. ${STOP_PLAN_INSTRUCTIONS}`;
}

const STOP_PLAN_OPENING = /^Stop the plan(?: "[\s\S]*")? now\. $/;

/** Whether *text* is a {@link stopPlanMessage}, whatever plan it names. */
export function isStopPlanMessage(text: string): boolean {
  const trimmed = text.trim();
  return (
    trimmed.endsWith(STOP_PLAN_INSTRUCTIONS) &&
    STOP_PLAN_OPENING.test(trimmed.slice(0, -STOP_PLAN_INSTRUCTIONS.length))
  );
}

/**
 * The message that saves the session's plan as a workflow named *name*.
 *
 * @param skillPrefix The harness's skill prefix, `"/"` or `"$"` for Codex's own CLI.
 * @param name The name the user picked, e.g. `"Triage flaky tests"`.
 */
export function saveWorkflowMessage(skillPrefix: string, name: string): string {
  return `${skillPrefix}${SAVE_WORKFLOW_SKILL} Save this session's plan as a workflow named "${name.trim()}".`;
}

/**
 * The first message of a session that drafts a new workflow from a description.
 * It names the save-workflow skill rather than invoking it: the agent, and with
 * it the skill prefix, can be changed after this is written.
 *
 * @param name The name the user picked, e.g. `"Triage flaky tests"`.
 * @param description What the workflow should do, e.g. `"Rerun the suite and file issues"`.
 */
export function createWorkflowPrompt(name: string, description: string): string {
  return `Use the ${SAVE_WORKFLOW_SKILL} skill to create a workflow named "${name.trim()}" from this description, without doing the work:\n\n${description.trim()}`;
}

/**
 * The planning chat proposes a graph and its description; Save plan in the editor applies them.
 * `firstRequest`, e.g. a {@link stepCommentMessage}, is the first edit; without one the agent asks.
 */
export function editWorkflowPlanPrompt(
  workflow: {
    id: string;
    name: string;
    description: string;
    steps: readonly WorkflowStep[];
  },
  firstRequest?: string,
): string {
  const hasSavedPlan = workflow.steps.length > 0;
  return [
    `Help me ${hasSavedPlan ? "edit" : "design"} the reusable workflow "${workflow.name}" (ID ${workflow.id}).`,
    `Workflow description: ${workflow.description}`,
    "This is a planning conversation. Load the existing workflow with sys_workflow_load. Explore context if useful, but do not execute the workflow or make changes to the project.",
    "Use sys_journal_write_plan to publish the proposed steps, and write a new plan whenever I ask for revisions. Keep step IDs stable. Do not set workflow_id on this journal plan: this conversation is for planning, not an execution run.",
    "Write each step's goal for me first, in plain language and short Markdown bullets, as the save-workflow skill's Step descriptions section shows: **Inputs:** (what it reads and from where, such as a Slack channel, a PR or another MCP server), **What it does:** (a few bullets) and **Outputs:** (what it produces, such as a PR link or a report). Put the exact commands, paths and flags a run needs after them, under **Details:**. A run works from the same goal, so keep those details.",
    "Set description on every plan you publish. Keep the current description's wording: change only what the proposed steps make inaccurate, add only what a run needs that it leaves out, and repeat it unchanged when it still fits. I review a changed description before Save plan applies it.",
    "The workflow already exists. Do not call sys_workflow_save or create another workflow. I will use Save plan on the workflow page to apply the proposal.",
    planStart(hasSavedPlan, firstRequest?.trim()),
  ].join("\n\n");
}

/** How the planning chat starts: from the saved plan or from scratch, with the user's first request if any. */
function planStart(hasSavedPlan: boolean, firstRequest: string | undefined): string {
  const fromSaved =
    "Read the saved plan and use it as the starting point. Preserve steps I haven't asked to change, and iterate with me on my requested edits";
  if (firstRequest) {
    const start = hasSavedPlan
      ? `${fromSaved}, starting with this one.`
      : "Draft a first proposal from this request, explain assumptions briefly, and iterate with me here.";
    return `${start}\n\n${firstRequest}`;
  }
  if (hasSavedPlan) {
    return "Read the saved plan and use it as the starting point. Ask what edits I want and wait for my answer before proposing or publishing changes. Preserve steps I haven't asked to change, and iterate with me on my requested edits.";
  }
  return "Draft a useful first proposal now, explain assumptions briefly, and iterate with me here.";
}

/**
 * The planning chat message asking the agent to revise step `number` for the user's comment.
 * A comment on the saved plan has the agent reload it, since the page may have edited its steps.
 */
export function stepCommentMessage({
  step,
  number,
  comment,
  revises,
}: {
  step: Pick<WorkflowStep, "id" | "name">;
  number: number;
  comment: string;
  revises: "saved" | "proposal";
}): string {
  return [
    `Comment on step ${number}, "${step.name}" (ID ${step.id}):`,
    comment.trim(),
    revises === "saved"
      ? "Start from the saved plan: load it again with sys_workflow_load, since I may have edited its steps on the workflow page. Revise this step to address my comment, change other steps only where it needs them, and publish the revised plan with sys_journal_write_plan."
      : "Start from your latest proposal. Revise this step to address my comment, change other steps only where it needs them, and publish the revised plan with sys_journal_write_plan.",
  ].join("\n\n");
}

/**
 * The first message of a session that runs one of the user's saved workflows.
 * Like {@link createWorkflowPrompt}, it names the skill rather than invoking it.
 *
 * @param workflow The saved workflow, e.g. `{ id: "0123…", name: "Triage flaky tests" }`.
 * @param details The user's additional instructions for this run, e.g.
 *   `"Only the tickets in PROJ-12"`, added as their own paragraph; may be empty.
 */
export function runSavedWorkflowPrompt(
  workflow: { id: string; name: string },
  details = "",
): string {
  const request = `Use the ${WORKFLOW_SKILL} skill to run the saved workflow "${workflow.name}" (ID ${workflow.id}).\n\nIf the session journal already contains this workflow's plan, continue that run without writing a second starting plan.`;
  return details.trim() ? `${request}\n\n${details.trim()}` : request;
}

/**
 * Read back a {@link savedWorkflowMessage}, directly or inside a trigger prompt.
 * Keep in sync with omnigent/server/scheduled/workflow_automations.py, which reads
 * the prompt below a trigger header the same way to keep these automations off a
 * reused session.
 *
 * @returns The workflow's ID and name and the run's details, or `null` for any other text.
 */
export function parseSavedWorkflowMessage(
  text: string,
): { id: string; name: string; details: string } | null {
  const instructions =
    decodeTriggerPrompt(text)?.instructions ??
    splitTriggerPrompt(stripTriggerHeader(text)).userPrompt;
  return parseSavedWorkflowRun(instructions);
}

/**
 * The automations that run the saved workflow *workflowId*, in list order: those saved
 * with it, or, from a server that doesn't store it, whose prompt runs it.
 */
export function automationsUsingWorkflow<T extends { prompt: string; workflowId?: string | null }>(
  automations: readonly T[],
  workflowId: string,
): T[] {
  return automations.filter(
    (automation) =>
      (automation.workflowId ?? parseSavedWorkflowMessage(automation.prompt)?.id) === workflowId,
  );
}
