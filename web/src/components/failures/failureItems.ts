// What the Failures tabs list: an automation's failed runs and sessions, and a board's stuck
// tickets, each reduced to one item with a cause to group by.

import { failureCodeDescription } from "@/components/blocks/StatusBlocks";
import type { Conversation } from "@/hooks/useConversations";
import { rowSessionState } from "@/hooks/useSessionState";
import type { FactoryStage, Ticket } from "@/lib/factoryApi";
import { isEndStage } from "@/lib/factoryStages";
import { describeRunFailure } from "@/lib/scheduleText";
import {
  lastRunSkippedForOfflineHost,
  type ScheduledTask,
  type ScheduledTaskRun,
} from "@/lib/scheduledTasksApi";
import { stalledFor } from "@/projectHome/FactoryTicketCardStatus";
import { askAudience } from "@/projectHome/factoryTicketDecision";
import { projectTicketPanelSearch } from "@/projectHome/projectHomeNavigation";

/** No polling: a tab left open reads again when the user returns to it. */
export const FAILURES_QUERY_OPTIONS = { staleTime: 60_000, refetchOnWindowFocus: true };

interface Failure {
  /** Items with the same cause share a group, under the newest one's reason. */
  cause: string;
  reason: string;
  /** Epoch seconds: when it failed, or since when it has been stuck. */
  at: number;
  fix?: string;
  detail?: string | null;
  errorCode?: string | null;
  /** The session to read for what happened. */
  sessionId?: string | null;
}

export interface FailureItem extends Failure {
  key: string;
  source: "automation" | "ticket";
  title: string;
  href: string;
  /** How often an automation failed, or 0 if its last run was only skipped; 1 for a ticket. */
  count: number;
  /** A ticket's board. */
  context?: string;
  status?: string | null;
}

export interface FailureGroup {
  cause: string;
  reason: string;
  fix?: string;
  items: FailureItem[];
}

/** The server sets it to the automation's id on each session an automation starts. */
const STARTED_BY_LABEL = "omnigent.scheduled_task_origin";
const WAITING = { cause: "waiting", reason: "Waiting for your answer or approval." };
// A prompt answered within this long is ordinary back and forth, not a stuck session.
const WAITING_AFTER_SECONDS = 30 * 60;
const SESSION_FAILED = "The session failed.";
const RECOVERED = "Last run succeeded";
const PAUSED = "Paused";

function firstLine(text: string | null | undefined): string {
  return text?.trim().split(/\r?\n/, 1)[0] ?? "";
}

/** The known text for a run's error code, else the server's own message. */
function runCause({ errorCode, errorDetail }: ScheduledTaskRun): { cause: string; reason: string } {
  const run = describeRunFailure(errorCode, "failed");
  const known = run.stage === null ? failureCodeDescription(errorCode) : run.reason;
  if (known) return { cause: known, reason: known };
  const detail = firstLine(errorDetail);
  const reason = detail ? detail.charAt(0).toUpperCase() + detail.slice(1) : run.reason;
  return { cause: errorCode ?? reason, reason };
}

/** What a session that the sidebar shows as failed or disconnected recorded about it. */
function recordedFailure(row: Conversation): Failure | null {
  const state = rowSessionState(row)?.kind;
  if (state !== "error" && state !== "disconnected") return null;
  const recorded = (field: string) => row.labels?.[`omnigent.last_task_error_${field}`];
  const errorCode = recorded("code") || (state === "disconnected" ? "runner_disconnected" : null);
  const known = recorded("title") || failureCodeDescription(errorCode);
  const reason = known || firstLine(recorded("message")) || SESSION_FAILED;
  return {
    cause: known || errorCode || reason,
    reason,
    at: Number(recorded("at")) || row.updated_at,
    fix: recorded("remediation") || undefined,
    detail: recorded("cause") || recorded("message"),
    errorCode,
    sessionId: row.id,
  };
}

function longWait(row: Conversation, now: number): Failure | null {
  const at = row.updated_at;
  const waiting = rowSessionState(row)?.kind === "awaiting" && now - at >= WAITING_AFTER_SECONDS;
  return waiting ? { ...WAITING, at, sessionId: row.id } : null;
}

/** How the automation stands since a run failed, or since its session did at *sessionFailedAt*. */
function automationStatus(task: ScheduledTask, sessionFailedAt = 0): string | null {
  if (task.state === "paused") return PAUSED;
  if (lastRunSkippedForOfflineHost(task)) return "Last run skipped";
  if (task.lastRunStatus === "failed") return "Still failing";
  // A run can succeed by delivering its prompt, before its session fails.
  const recovered = task.lastRunStatus === "succeeded" && (task.lastRunAt ?? 0) >= sessionFailedAt;
  return recovered ? RECOVERED : null;
}

/**
 * One item per automation and cause since *since*: its failed *runs*, its *sessions* that
 * failed or wait on the user, and a last run skipped because its host was offline.
 */
export function automationFailures(
  runs: readonly ScheduledTaskRun[],
  sessions: readonly Conversation[],
  tasks: readonly ScheduledTask[],
  { since, now }: { since: number; now: number },
): FailureItem[] {
  const tasksById = new Map(tasks.map((task) => [task.id, task]));
  const failures = runs.flatMap((run): (Failure & { task: ScheduledTask; ofSession?: true })[] => {
    const task = tasksById.get(run.scheduledTaskId);
    const { errorCode, errorDetail: detail, conversationId: sessionId } = run;
    const at = run.finishedAt ?? run.scheduledAt;
    return task ? [{ task, ...runCause(run), at, detail, errorCode, sessionId }] : [];
  });
  const failedRuns = [...failures];
  for (const row of sessions) {
    const failure = recordedFailure(row) ?? longWait(row, now);
    if (!failure || failure.at < since) continue;
    for (const task of tasks) {
      const continued = task.sessionMode === "continue" && task.sessionId === row.id;
      if (!continued && row.labels?.[STARTED_BY_LABEL] !== task.id) continue;
      // A failed run stands for the session it started, but not for a question asked since. A
      // continued session outlives its runs, so only the same failure is already counted.
      const counted = failedRuns.some(
        (run) =>
          run.task === task &&
          run.sessionId === row.id &&
          (run.cause === failure.cause || (!continued && failure.cause !== WAITING.cause)),
      );
      if (!counted) failures.push({ task, ...failure, ofSession: true });
    }
  }
  const items = new Map<string, FailureItem>();
  const add = ({ task, ofSession, ...failure }: (typeof failures)[number], count: number) => {
    const key = `automation:${task.id}:${failure.cause}`;
    const newest = items.get(key);
    if (newest) {
      newest.count += count;
      newest.sessionId ??= failure.sessionId;
      return;
    }
    items.set(key, {
      ...failure,
      key,
      source: "automation",
      title: task.name,
      href: `/tasks/${encodeURIComponent(task.id)}`,
      count,
      status: automationStatus(task, ofSession && failure.at),
    });
  };
  for (const failure of failures.sort((left, right) => right.at - left.at)) add(failure, 1);
  for (const task of tasks) {
    const at = task.lastRunAt ?? task.createdAt;
    if (task.state !== "active" || !lastRunSkippedForOfflineHost(task) || at < since) continue;
    const { reason } = describeRunFailure(task.lastRunErrorCode, "skipped");
    add({ task, cause: reason, reason, at, errorCode: task.lastRunErrorCode }, 0);
  }
  return [...items.values()];
}

const STOPPED: Record<string, string> = {
  error: "The agent on this ticket stopped with an error.",
  disconnected: "The agent on this ticket lost its connection.",
};
// The states in which the server's own stall check leaves an agent alone.
const MAY_BE_WORKING = ["running", "waiting", "waiting for approval", "unknown"];

/** Whether an item says only that its agent stopped, not why. */
export function agentStopped({ cause }: FailureItem): boolean {
  return Object.values(STOPPED).includes(cause);
}

function ticketFailure(ticket: Ticket, viewerId: string | null, nowMs: number): Failure | null {
  const { ask, card_status: status } = ticket;
  if (ask && askAudience(ask, viewerId).kind !== "others") {
    const at = ask.raised_at ?? ticket.updated_at;
    return { ...WAITING, at, detail: ask.question, sessionId: ask.raised_by_session_id };
  }
  const agents = (status?.agents ?? []).map((agent) => ({ ...agent, at: agent.last_update ?? 0 }));
  const waiting = agents.find(
    ({ state, at }) =>
      state === "waiting for approval" && at > 0 && nowMs / 1000 - at >= WAITING_AFTER_SECONDS,
  );
  if (waiting) return { ...WAITING, at: waiting.at, sessionId: waiting.session_id };
  // The server keeps no stall clock for a ticket nobody is assigned to, so a stopped agent
  // counts by itself, unless another one took over.
  const latest = agents.sort((left, right) => right.at - left.at).at(0);
  const stopped = latest && STOPPED[latest.state];
  if (stopped && !agents.some(({ state }) => MAY_BE_WORKING.includes(state)))
    return {
      cause: stopped,
      reason: stopped,
      at: latest.at || ticket.updated_at,
      sessionId: latest.session_id,
    };
  if (!status?.stall || stalledFor(status, nowMs) === null) return null;
  const reason = "No agent is working on this ticket.";
  return { cause: reason, reason, at: status.stall.idle_since, sessionId: latest?.session_id };
}

/** Unfinished tickets that wait on the viewer or are stuck, however long ago that began. */
export function ticketFailures(
  tickets: readonly Ticket[],
  {
    board,
    stages,
    search,
    viewerId,
    nowMs,
  }: {
    board: string;
    stages: readonly FactoryStage[];
    /** The board's current query, so a ticket opens beside the list. */
    search: URLSearchParams;
    viewerId: string | null;
    nowMs: number;
  },
): FailureItem[] {
  return tickets.flatMap((ticket): FailureItem[] => {
    const stage = stages.find(({ id }) => id === ticket.stage_id);
    const failure = isEndStage(stages, stage) ? null : ticketFailure(ticket, viewerId, nowMs);
    if (!failure) return [];
    return [
      {
        ...failure,
        key: `ticket:${ticket.id}`,
        source: "ticket",
        title: ticket.number ? `T-${ticket.number} ${ticket.title}` : ticket.title,
        href: projectTicketPanelSearch(ticket.id, search),
        count: 1,
        context: board,
      },
    ];
  });
}

/** *items* with why each stopped agent stopped, where its row in *sessions* recorded that. */
export function withRecordedCauses(
  items: readonly FailureItem[],
  sessions: readonly Conversation[],
): FailureItem[] {
  const sessionsById = new Map(sessions.map((row) => [row.id, row]));
  return items.map((item) => {
    const row = agentStopped(item) ? sessionsById.get(item.sessionId ?? "") : undefined;
    const recorded = row && recordedFailure(row);
    if (!recorded || recorded.reason === SESSION_FAILED) return item;
    return { ...item, ...recorded, at: item.at };
  });
}

/** Items by cause: the most widespread cause first, then the newest. */
export function groupFailures(items: readonly FailureItem[]): FailureGroup[] {
  const groups = new Map<string, FailureGroup>();
  for (const item of [...items].sort((left, right) => right.at - left.at)) {
    const { cause, reason, fix } = item;
    const group = groups.get(cause);
    if (group) group.items.push(item);
    else groups.set(cause, { cause, reason, fix, items: [item] });
  }
  // Stable sorts, so ties stay newest first. What needs no attention now goes last.
  const settled = ({ status }: FailureItem) => Number(status === RECOVERED || status === PAUSED);
  for (const { items: grouped } of groups.values())
    grouped.sort((left, right) => settled(left) - settled(right));
  return [...groups.values()].sort((left, right) => right.items.length - left.items.length);
}
