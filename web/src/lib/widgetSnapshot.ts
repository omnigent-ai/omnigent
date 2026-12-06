// The summary the iOS home-screen widgets show. The widgets run outside the web
// view and can't sign in to the server, so the web app, which already holds the
// session list, automations and task plans, builds this summary and hands it to
// the shell (`publishWidgetSnapshot`). The shell stores it where the widgets read
// it; `web/ios/Omnigent/Shared/WidgetSnapshot.swift` decodes the same shape.

import type { Conversation } from "@/hooks/useConversations";
import type { ScheduledTask, ScheduledTaskRunStatus } from "@/lib/scheduledTasksApi";
import { planName, sessionTaskList, type JournalEntry, type StepState } from "@/lib/sessionJournal";

/** Bump when a field changes meaning; the shell drops versions it doesn't know. */
export const WIDGET_SNAPSHOT_VERSION = 1;
export const WIDGET_SESSION_LIMIT = 12;
export const WIDGET_AUTOMATION_LIMIT = 12;
export const WIDGET_STEP_LIMIT = 12;
/** Sessions whose task plans are loaded for the widgets; each costs one journal read. */
export const WIDGET_PLAN_SESSION_LIMIT = 4;
const WIDGET_TEXT_LIMIT = 120;

/** Where a session stands for the widgets, most urgent first. */
export type WidgetSessionState = "needs_input" | "running" | "failed" | "unread" | "idle";

const STATE_PRIORITY: Record<WidgetSessionState, number> = {
  needs_input: 0,
  running: 1,
  failed: 2,
  unread: 3,
  idle: 4,
};

export interface WidgetPlanStep {
  name: string;
  state: StepState;
}

export interface WidgetPlan {
  /** The plan's goal in a few words; null for the agent's own task list. */
  name: string | null;
  /** Steps that ended, done or failed. */
  finished: number;
  total: number;
  steps: WidgetPlanStep[];
}

export interface WidgetSession {
  id: string;
  title: string;
  state: WidgetSessionState;
  /** Epoch seconds. */
  updatedAt: number;
  agentName: string | null;
  /** Why the agent waits on a terminal prompt, e.g. "permission prompt". */
  blockedOn: string | null;
  plan: WidgetPlan | null;
}

export interface WidgetAutomation {
  id: string;
  name: string;
  /** Epoch seconds of the next run the server scheduled; null when none is armed. */
  nextRunAt: number | null;
  lastRunAt: number | null;
  lastRunStatus: ScheduledTaskRunStatus | null;
  lastRunSessionId: string | null;
  paused: boolean;
}

export interface WidgetSnapshot {
  version: number;
  /** Epoch seconds when the web app built the snapshot. */
  generatedAt: number;
  counts: {
    needsInput: number;
    running: number;
    unread: number;
    /** Automations whose newest run failed. */
    failedAutomations: number;
  };
  sessions: WidgetSession[];
  automations: WidgetAutomation[];
  /** Whether the server has a page per automation (`/tasks/<id>`). */
  automationPages: boolean;
}

export interface WidgetSnapshotInput {
  conversations: readonly Conversation[];
  automations: readonly ScheduledTask[];
  /** Loaded journals by session id; a missing session has no plan. */
  journals: ReadonlyMap<string, readonly JournalEntry[]>;
  /** Whether a session shows as unread, as the sidebar decides it. */
  isUnread: (conversation: Conversation) => boolean;
  automationPages: boolean;
  nowMs: number;
}

function clip(text: string): string {
  const trimmed = text.trim();
  return trimmed.length > WIDGET_TEXT_LIMIT
    ? `${trimmed.slice(0, WIDGET_TEXT_LIMIT - 1)}…`
    : trimmed;
}

function needsInput(conversation: Conversation): boolean {
  return (conversation.pending_elicitations_count ?? 0) > 0 || !!conversation.blocked_on;
}

function isWorking(conversation: Conversation): boolean {
  return conversation.status === "running" || conversation.background_work_running === true;
}

/** Where *conversation* stands, matching the sidebar's attention and working dots. */
export function widgetSessionState(
  conversation: Conversation,
  unread: boolean,
): WidgetSessionState {
  if (needsInput(conversation)) return "needs_input";
  if (isWorking(conversation)) return "running";
  if (conversation.status === "failed") return "failed";
  return unread ? "unread" : "idle";
}

/** The sessions the widgets list, most urgent and then newest first. */
export function rankWidgetSessions(
  conversations: readonly Conversation[],
  isUnread: (conversation: Conversation) => boolean,
): { conversation: Conversation; state: WidgetSessionState }[] {
  return conversations
    .filter((conversation) => !conversation.archived && !conversation.provisional)
    .map((conversation) => ({
      conversation,
      state: widgetSessionState(conversation, isUnread(conversation)),
    }))
    .sort(
      (left, right) =>
        STATE_PRIORITY[left.state] - STATE_PRIORITY[right.state] ||
        right.conversation.updated_at - left.conversation.updated_at,
    );
}

/** The sessions whose journals the widgets need: the first few that list. */
export function widgetPlanSessionIds(
  conversations: readonly Conversation[],
  isUnread: (conversation: Conversation) => boolean,
): string[] {
  return rankWidgetSessions(conversations, isUnread)
    .slice(0, WIDGET_PLAN_SESSION_LIMIT)
    .map(({ conversation }) => conversation.id);
}

/** A session's plan as the Tasks tab shows it, or null when it has none. */
export function widgetPlan(
  entries: readonly JournalEntry[],
  sessionWorking: boolean,
  awaitingUser: boolean,
): WidgetPlan | null {
  const { plan, progress } = sessionTaskList(entries, [], sessionWorking, awaitingUser);
  if (progress.length === 0) return null;
  // A long plan keeps the steps around the one that matters now, so the widget can
  // still name it: a step waiting for the user, else a running one, else the first open.
  const focus = [
    (state: StepState) => state === "needs_input",
    (state: StepState) => state === "running",
    (state: StepState) => state !== "done" && state !== "failed",
  ]
    .map((matches) => progress.findIndex((item) => matches(item.state)))
    .find((index) => index !== -1);
  const start = Math.max(
    0,
    Math.min((focus ?? progress.length) - 1, progress.length - WIDGET_STEP_LIMIT),
  );
  return {
    name: planName(plan) ? clip(planName(plan) as string) : null,
    finished: progress.filter((item) => item.state === "done" || item.state === "failed").length,
    total: progress.length,
    steps: progress
      .slice(start, start + WIDGET_STEP_LIMIT)
      .map((item) => ({ name: clip(item.step.name || item.step.id), state: item.state })),
  };
}

function epochSeconds(iso: string | null): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? Math.floor(ms / 1000) : null;
}

/** Active automations by their next run, soonest first, then paused ones by name. */
function rankAutomations(automations: readonly ScheduledTask[]): ScheduledTask[] {
  const next = (task: ScheduledTask) =>
    task.state === "paused" ? Infinity : (epochSeconds(task.nextRunAt) ?? Infinity);
  return [...automations].sort(
    (left, right) => next(left) - next(right) || left.name.localeCompare(right.name),
  );
}

export function buildWidgetSnapshot(input: WidgetSnapshotInput): WidgetSnapshot {
  const ranked = rankWidgetSessions(input.conversations, input.isUnread);
  const sessions: WidgetSession[] = ranked
    .slice(0, WIDGET_SESSION_LIMIT)
    .map(({ conversation, state }) => {
      const entries = input.journals.get(conversation.id);
      return {
        id: conversation.id,
        title: clip(conversation.title || "Untitled session"),
        state,
        updatedAt: Math.floor(conversation.updated_at),
        agentName: conversation.agent_name ? clip(conversation.agent_name) : null,
        blockedOn: conversation.blocked_on ? clip(conversation.blocked_on) : null,
        plan: entries
          ? widgetPlan(entries, isWorking(conversation), needsInput(conversation))
          : null,
      };
    });
  const automations: WidgetAutomation[] = rankAutomations(input.automations)
    .slice(0, WIDGET_AUTOMATION_LIMIT)
    .map((task) => ({
      id: task.id,
      name: clip(task.name || "Untitled automation"),
      nextRunAt: task.state === "paused" ? null : epochSeconds(task.nextRunAt),
      lastRunAt: task.lastRunAt === null ? null : Math.floor(task.lastRunAt),
      lastRunStatus: task.lastRunStatus,
      lastRunSessionId: task.lastRunConversationId,
      paused: task.state === "paused",
    }));
  const count = (state: WidgetSessionState) => ranked.filter((row) => row.state === state).length;
  return {
    version: WIDGET_SNAPSHOT_VERSION,
    generatedAt: Math.floor(input.nowMs / 1000),
    counts: {
      needsInput: count("needs_input"),
      running: count("running"),
      unread: count("unread"),
      failedAutomations: input.automations.filter((task) => task.lastRunStatus === "failed").length,
    },
    sessions,
    automations,
    automationPages: input.automationPages,
  };
}
