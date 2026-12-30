// What the Failures page lists: failed automation runs, failed or waiting sessions and stuck
// tickets, each reduced to one item with a cause to group by.

import { failureCodeDescription } from "@/components/blocks/StatusBlocks";
import type { Conversation, ProjectSummary } from "@/hooks/useConversations";
import { rowSessionState } from "@/hooks/useSessionState";
import type { Ticket } from "@/lib/factoryApi";
import { factoryTicketPath } from "@/lib/factoryTicketReferences";
import { describeRunFailure } from "@/lib/scheduleText";
import {
  lastRunSkippedForOfflineHost,
  type ScheduledTask,
  type ScheduledTaskRun,
} from "@/lib/scheduledTasksApi";
import { stalledFor } from "@/projectHome/FactoryTicketCardStatus";
import { askAudience } from "@/projectHome/factoryTicketDecision";
import {
  PROJECT_ID_PARAM,
  projectHomePath,
  projectTicketPanelSearch,
} from "@/projectHome/projectHomeNavigation";
import { conversationDisplayLabel } from "@/shell/sidebarNav";

export interface FailureItem {
  key: string;
  source: "automation" | "session" | "ticket";
  title: string;
  href: string;
  /** Items with the same cause share a group, under the newest one's reason. */
  cause: string;
  reason: string;
  /** Epoch seconds: the newest failure, or since when it has been stuck. */
  at: number;
  /** An automation's failed runs, or 0 if its last run was only skipped; 1 for other sources. */
  count: number;
  /** A ticket's board. */
  context?: string;
  fix?: string;
  detail?: string | null;
  errorCode?: string | null;
  status?: string | null;
  /** The session to read for what happened. */
  sessionId?: string | null;
}

export interface FailureGroup {
  cause: string;
  reason: string;
  fix?: string;
  items: FailureItem[];
}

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

function automationStatus(task: ScheduledTask): string | null {
  if (task.state === "paused") return PAUSED;
  if (lastRunSkippedForOfflineHost(task)) return "Last run skipped";
  if (task.lastRunStatus === "failed") return "Still failing";
  return task.lastRunStatus === "succeeded" ? RECOVERED : null;
}

/**
 * One item per automation and cause, from *runs* newest first, plus the active automations
 * whose last run since *since* was skipped because its host was offline.
 */
export function automationFailures(
  runs: readonly ScheduledTaskRun[],
  tasks: readonly ScheduledTask[],
  since: number,
): FailureItem[] {
  const tasksById = new Map(tasks.map((task) => [task.id, task]));
  const items = new Map<string, FailureItem>();
  const describe = (task: ScheduledTask, cause: string, reason: string) => ({
    key: `automation:${task.id}:${cause}`,
    source: "automation" as const,
    title: task.name,
    href: `/tasks/${encodeURIComponent(task.id)}`,
    cause,
    reason,
    status: automationStatus(task),
  });
  for (const run of runs) {
    const task = tasksById.get(run.scheduledTaskId);
    if (!task) continue;
    const { cause, reason } = runCause(run);
    const item = describe(task, cause, reason);
    const at = run.finishedAt ?? run.scheduledAt;
    const newest = items.get(item.key);
    if (newest) {
      newest.count += 1;
      newest.at = Math.max(newest.at, at);
      newest.sessionId ??= run.conversationId;
    } else {
      items.set(item.key, {
        ...item,
        at,
        count: 1,
        detail: run.errorDetail,
        errorCode: run.errorCode,
        sessionId: run.conversationId,
      });
    }
  }
  for (const task of tasks) {
    if (task.state !== "active" || !lastRunSkippedForOfflineHost(task)) continue;
    const { reason } = describeRunFailure(task.lastRunErrorCode, "skipped");
    const item = describe(task, reason, reason);
    const at = task.lastRunAt ?? task.createdAt;
    if (at >= since && !items.has(item.key))
      items.set(item.key, { ...item, at, count: 0, errorCode: task.lastRunErrorCode });
  }
  return [...items.values()];
}

/**
 * Sessions the sidebar shows as failed or disconnected, or as waiting on the user for a
 * while, since *since*. A failed one in *covered* is listed with its automation instead.
 */
export function sessionFailures(
  rows: readonly Conversation[],
  { since, now, covered }: { since: number; now: number; covered: ReadonlySet<string | null> },
): FailureItem[] {
  return rows.flatMap((row): FailureItem[] => {
    const state = rowSessionState(row)?.kind;
    const base = {
      key: `session:${row.id}`,
      source: "session" as const,
      title: conversationDisplayLabel(row),
      href: `/c/${encodeURIComponent(row.id)}`,
      count: 1,
      sessionId: row.id,
    };
    if (state === "error" || state === "disconnected") {
      const recorded = (field: string) => row.labels?.[`omnigent.last_task_error_${field}`];
      const at = Number(recorded("at")) || row.updated_at;
      if (at < since || covered.has(row.id)) return [];
      const errorCode =
        recorded("code") || (state === "disconnected" ? "runner_disconnected" : null);
      const known = recorded("title") || failureCodeDescription(errorCode);
      const reason = known || firstLine(recorded("message")) || SESSION_FAILED;
      const cause = known || errorCode || reason;
      const detail = recorded("cause") || recorded("message");
      const fix = recorded("remediation") || undefined;
      return [{ ...base, at, cause, reason, errorCode, detail, fix }];
    }
    const at = row.updated_at;
    if (state !== "awaiting" || at < since || now - at < WAITING_AFTER_SECONDS) return [];
    return [{ ...base, ...WAITING, at }];
  });
}

const STALL_REASONS: Record<string, string> = {
  error: "The agent on this ticket stopped with an error.",
  disconnected: "The agent on this ticket lost its connection.",
};

/** Tickets waiting on the viewer or with nobody working on them, however long ago that began. */
export function ticketFailures(
  project: ProjectSummary,
  tickets: readonly Ticket[],
  viewerId: string | null,
  nowMs: number,
): FailureItem[] {
  return tickets.flatMap((ticket): FailureItem[] => {
    const { ask, card_status: status } = ticket;
    const reference = ticket.number ? `T-${ticket.number}` : null;
    const panel = new URLSearchParams({ [PROJECT_ID_PARAM]: project.id });
    const base = {
      key: `ticket:${ticket.id}`,
      source: "ticket" as const,
      title: reference ? `${reference} ${ticket.title}` : ticket.title,
      href: reference
        ? factoryTicketPath(project.id, reference)
        : projectHomePath(project.name) + projectTicketPanelSearch(ticket.id, panel),
      count: 1,
      context: project.name,
    };
    if (ask && askAudience(ask, viewerId).kind !== "others") {
      const at = ask.raised_at ?? ticket.updated_at;
      const sessionId = ask.raised_by_session_id;
      return [{ ...base, ...WAITING, at, detail: ask.question, sessionId }];
    }
    if (!status?.stall || stalledFor(status, nowMs) === null) return [];
    const agents = status.agents ?? [];
    const stopped =
      agents.find((agent) => agent.state === "error") ??
      agents.find((agent) => agent.state === "disconnected");
    const reason = STALL_REASONS[stopped?.state ?? ""] ?? "No agent is working on this ticket.";
    const sessionId = (stopped ?? agents[0])?.session_id;
    return [{ ...base, at: status.stall.idle_since, cause: reason, reason, sessionId }];
  });
}

/**
 * Sessions and tickets without repeats: a ticket stands for the session working on it, and
 * takes the cause that session recorded.
 */
export function mergeTicketSessions(
  sessions: readonly FailureItem[],
  tickets: readonly FailureItem[],
): FailureItem[] {
  const bySession = new Map(sessions.map((session) => [session.sessionId, session]));
  const onTickets = new Set(tickets.map((ticket) => ticket.sessionId));
  return [
    ...sessions.filter((session) => !onTickets.has(session.sessionId)),
    ...tickets.map((ticket) => {
      const session = bySession.get(ticket.sessionId);
      if (!session || ticket.cause === WAITING.cause || session.reason === SESSION_FAILED)
        return ticket;
      const { cause, reason, fix, detail, errorCode } = session;
      return { ...ticket, cause, reason, fix, detail, errorCode };
    }),
  ];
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
