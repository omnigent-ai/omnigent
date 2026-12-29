// Hand-written client for the `/v1/scheduled-tasks` endpoints, mirroring
// `omnigent/server/routes/scheduled_tasks.py`. Follows the same conventions as
// the sibling `sessionsApi.ts`: requests go through the Vite `/v1` proxy, the
// wire is snake_case while the TS surface is camelCase, and non-OK responses
// throw a typed error carrying the server's machine-readable `code`.
//
// A scheduled task is a saved prompt that fires an agent session on a recurring
// RFC-5545 RRULE schedule. `host_id` / `workspace` are optional (post-FU-3):
// omit both and the server resolves the owner's connected host + its home dir
// at fire time. Sandbox tasks instead accept a repository URL as workspace.

import type { GitProviderDisplay } from "./gitProviders";
import { authenticatedFetch } from "./identity";
import { resolvedLocalTimezone } from "./timezones";
import type { JournalEntry, JournalPlanStep } from "./sessionJournal";
import { startTimedInteraction } from "./analyticsEmit";
import {
  omnigentEventTriggerFromWire,
  type OmnigentEventTriggerConfig,
} from "./omnigentEventTriggers";
import { browserAgentToolsRequestHeaders } from "@/components/BrowserPane/agentTools/preferences";

export const RANDOM_WORKTREE_BASE_REF = "HEAD";

/** The most retries an automation can have, and how many a new one starts with, as on the server. */
export const MAX_SCHEDULED_TASK_RETRIES = 5;
/** The most policies an automation can give the sessions its runs start. */
export const MAX_SCHEDULED_TASK_POLICIES = 16;

/** A policy an automation gives every session its runs start. */
export interface ScheduledTaskPolicy {
  /** The policy's name in the session, unique within the automation. */
  name: string;
  /** Dotted path of a handler in the policy registry. */
  handler: string;
  /** Arguments for a handler that is a factory; absent for one called as it is. */
  factoryParams?: Record<string, unknown>;
}

interface ScheduledTaskPolicyWire {
  name: string;
  handler: string;
  factory_params?: Record<string, unknown> | null;
}

function policyFromWire(wire: ScheduledTaskPolicyWire): ScheduledTaskPolicy {
  return {
    name: wire.name,
    handler: wire.handler,
    ...(wire.factory_params != null ? { factoryParams: wire.factory_params } : {}),
  };
}

function policyToWire(policy: ScheduledTaskPolicy): ScheduledTaskPolicyWire {
  return {
    name: policy.name,
    handler: policy.handler,
    ...(policy.factoryParams !== undefined ? { factory_params: policy.factoryParams } : {}),
  };
}
export const DEFAULT_SCHEDULED_TASK_RETRIES = 2;

/** What a due run does while the previous run is still going. */
export type ScheduledTaskOverlapMode = "allow" | "skip" | "queue";

/** Lifecycle state of a scheduled task. `paused` tasks don't fire. */
export type ScheduledTaskState = "active" | "paused";

/**
 * Where each firing runs. `connected_host` pins/resolves the owner's own
 * machine; `managed_sandbox` provisions a FRESH server-managed sandbox per
 * firing (no host, optional repository URL), using the server's normal sandbox lifecycle.
 */
export type ScheduledTaskExecutionTarget = "connected_host" | "managed_sandbox";

/** Whether each run starts a new session or continues one. */
export type ScheduledTaskSessionMode = "new" | "continue";

/** The caller's role on a task: its owner, or someone it is shared with, who may only read it. */
export type ScheduledTaskViewerRole = "owner" | "viewer";

/** Terminal + in-flight statuses a single run can hold. */
export type ScheduledTaskRunStatus =
  "scheduled" | "starting" | "running" | "succeeded" | "failed" | "skipped" | "incomplete";

export interface VerifiedScheduledTaskManagedBy {
  kind: "slack_binding" | "connection_rule";
  project_id: string;
  connection_id: string;
  provider: "slack" | "jira" | "linear" | "github" | "pagerduty";
  watcher: "current" | "retiring";
  slack_channel_id: string | null;
  run_blocked_reason: string | null;
}

export type ScheduledTaskManagedBy = VerifiedScheduledTaskManagedBy | { kind: "unverified" };

/**
 * A scheduled task, camelCased from the server's `_to_response` shape. The
 * server preserves the JSON key `owner_user_id` for the owning user even though
 * the DB column is `user_id`; it's surfaced here as `ownerUserId`.
 */
export interface ScheduledTask {
  readonly managedBy?: ScheduledTaskManagedBy | null;
  id: string;
  name: string;
  prompt: string;
  /**
   * RFC-5545 recurrence rule, e.g. `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=8;BYMINUTE=0`.
   * Null for a trigger automation when the server decides when it polls (automations v2).
   */
  rrule: string | null;
  /** The Omnigent events that run the task instead of its schedule; `null` for other tasks. */
  triggerConfig?: OmnigentEventTriggerConfig | null;
  /** Owning user, or `null` in single-user / auth-disabled deployments. */
  ownerUserId: string | null;
  agentId: string;
  /** IANA timezone the RRULE is evaluated in, e.g. `America/Los_Angeles`. */
  timezone: string;
  createdAt: number;
  updatedAt: number;
  modelOverride: string | null;
  reasoningEffort: string | null;
  /**
   * Harness-specific permission or execution mode, e.g. `acceptEdits`, or `null`
   * to use the agent's configured default. The server derives the runner's
   * `--permission-mode` launch arg from it at fire time.
   */
  permissionMode: string | null;
  /** Per-run cost limit in USD; null/absent adds no automation-specific cap. */
  maxCostUsd?: number | null;
  /** Whether new run sessions, and sessions runs launch, notify the owner; false mutes them. */
  notifications?: boolean;
  /** Retries of a run whose startup failed before its prompt reached the agent; 0 never retries. */
  maxRetries?: number;
  /** What a due run does while the previous run is still going; absent means `"allow"`. */
  overlapMode?: ScheduledTaskOverlapMode;
  /** MCP services every session the automation creates starts with. */
  mcpServices: string[];
  /** Policies every session a run starts is given; absent on servers without them. */
  policies?: ScheduledTaskPolicy[];
  /** `"continue"` sends every run's prompt into `sessionId` instead of a new session. */
  sessionMode: ScheduledTaskSessionMode;
  /** The session a `"continue"` task sends to; `null` until its first run creates one. */
  sessionId: string | null;
  /** Host directory or sandbox repository URL; null uses the target default. */
  workspace: string | null;
  /** Base ref for a fresh random worktree; null/absent uses the selected directory. */
  baseBranch?: string | null;
  /** Pinned host, or `null` (server resolves the connected host at fire time). */
  hostId: string | null;
  /** Where firings run — a connected host, or a fresh managed sandbox per fire. */
  executionTarget: ScheduledTaskExecutionTarget;
  /** Project every fired session is filed into, or `null` to leave them unfiled. */
  projectId: string | null;
  /**
   * The session every run copies: a session the server copied when
   * the automation was created from a session. Each run starts a new session
   * with this session's history. `null`/absent for ordinary automations.
   */
  sourceSessionId?: string | null;
  /**
   * The saved workflow every run starts as a run of, whose run message `prompt` holds.
   * `null` for other automations, and from servers that don't store it.
   */
  workflowId?: string | null;
  /** The specifics each run of `workflowId` carries; `null` without a workflow. */
  workflowDetails?: string | null;
  state: ScheduledTaskState;
  /** Epoch seconds of the last fire, or `null` if it has never fired. */
  lastRunAt: number | null;
  /**
   * Status of the task's MOST RECENT run (`succeeded` / `failed` / `skipped` /
   * `starting` / `running` / `scheduled` / `incomplete`), or `null` when the task has never
   * run. Server-computed from the latest run row so the list can show a
   * completion badge without a per-row `/runs` fetch.
   */
  lastRunStatus: ScheduledTaskRunStatus | null;
  /** The most recent run's error code, e.g. `"host_offline"`; `null` when it has none. */
  lastRunErrorCode?: string | null;
  lastRunConversationId: string | null;
  /**
   * ISO-8601 timestamp of the next scheduled fire, computed by the SERVER's
   * live scheduler (its authoritative anchor), or `null` when the task is
   * paused / not armed. Never recompute this on the client — a client-computed
   * next-run can't match the server anchor for INTERVAL>1 rules.
   */
  nextRunAt: string | null;
  /** `"viewer"` when the task is shared with the caller; absent (older servers) means owner. */
  viewerRole?: ScheduledTaskViewerRole;
  /** The owner's display name, sent to a viewer; `null` for the owner. */
  ownerDisplayName?: string | null;
  /**
   * `false` when the server can't keep grants for this automation, e.g. a legacy
   * one. Absent counts as shareable.
   */
  shareable?: boolean;
  /**
   * Epoch seconds the owner last opened this automation. `undefined` when the server doesn't
   * track access (flag off, older server, or a shared viewer); `null` when it tracks access
   * but nobody has opened the automation yet.
   */
  lastAccessedAt?: number | null;
}

/** One run of a scheduled task, camelCased from `_run_to_response`. */
export interface ScheduledTaskRun {
  /** Current cumulative session cost; null when not reported (not a per-run delta). */
  sessionCostUsd: number | null;
  /** Current session approvals, shared by every run using that session. */
  conversationPendingApprovals?: number;
  id: string;
  scheduledTaskId: string;
  status: ScheduledTaskRunStatus;
  scheduledAt: number;
  conversationId: string | null;
  firedAt: number | null;
  finishedAt: number | null;
  /** Queryable failure classification, e.g. `no_online_host`; `null` on success. */
  errorCode: string | null;
  /** 0 for an occurrence's first try, then 1, 2, ... for its automatic retries. */
  retryAttempt?: number;
  /**
   * The server's description of the failure, e.g. a sandbox provider's recovery
   * steps, capped server-side; `null` when the run recorded none.
   */
  errorDetail: string | null;
  /** Epoch seconds of the conversation's last update; `null` for runs without a conversation. */
  conversationUpdatedAt: number | null;
  /**
   * The session's status as `GET /v1/sessions` reports it (`"idle"`, `"running"` or
   * `"failed"`), without that list's sub-agent roll-up; `null` for runs without a conversation.
   */
  conversationStatus: string | null;
  /**
   * When the caller last saw the conversation (epoch seconds), as `viewer_last_seen` in
   * `GET /v1/sessions`; `null` if never, or for runs without a conversation.
   */
  viewerLastSeen: number | null;
  /**
   * Whether the caller has explicitly marked this conversation unread (server-side
   * `viewer_unread`); `null` for runs without a conversation. Hydrates
   * `useUnseenConversations` on load so the dot can be computed without per-row fetches.
   */
  viewerUnread: boolean | null;
}

/** Fixed analytics labels; keep in sync with omnigent/server/scheduled/telemetry.py. */
export const AUTOMATION_TEMPLATE_IDS = [
  "custom",
  "jira",
  "slack",
  "github",
  "linear",
  "pagerduty",
  "google_calendar",
  "follow-up-monitor",
  "pr-sweep",
  "news-digest",
] as const;
export type AutomationTemplateId = (typeof AUTOMATION_TEMPLATE_IDS)[number];

/** Body for `POST /v1/scheduled-tasks`. */
export interface CreateScheduledTaskInput {
  /** Diagnostic creation attribution, sent as headers for older-server compatibility. */
  templateId?: AutomationTemplateId;
  name: string;
  /** Required unless `workflowId` names the saved workflow to run. */
  prompt?: string;
  /**
   * A saved workflow every run starts as a run of, on a server that advertises
   * `scheduled_task_workflow_id`; the server writes the prompt that runs it. `null` names none.
   */
  workflowId?: string | null;
  /** This run's specifics for `workflowId`. */
  workflowDetails?: string;
  /** Required unless `triggerConfig` runs the task on events, for which the server sets one. */
  rrule?: string;
  /** Runs the task on Omnigent events, on a server with the `session_triggers` feature on. */
  triggerConfig?: OmnigentEventTriggerConfig;
  agentId: string;
  timezone?: string;
  modelOverride?: string | null;
  reasoningEffort?: string | null;
  /** Harness-specific permission or execution mode; omit for the agent default. */
  permissionMode?: string | null;
  /** Optional per-run cost limit in USD; omit for no automation-specific cap. */
  maxCostUsd?: number | null;
  /** False mutes the sessions runs start for the owner; omit to keep notifications on. */
  notifications?: boolean;
  /**
   * Retries of a failed startup. Leave out for a server without retries, which
   * rejects the field; one with them then picks its own default.
   */
  maxRetries?: number;
  /** Omit to start every run (`"allow"`). */
  overlapMode?: ScheduledTaskOverlapMode;
  /** MCP services every run starts with; omit for none. */
  mcpServices?: string[];
  /** Policies every session a run starts is given; omit for none. */
  policies?: ScheduledTaskPolicy[];
  /** `"continue"` keeps one session across runs; omit for a new session per run. */
  sessionMode?: ScheduledTaskSessionMode;
  /** Host directory (requires hostId), or a repository URL for a sandbox. */
  workspace?: string | null;
  baseBranch?: string | null;
  /** Optional pinned host. */
  hostId?: string | null;
  /**
   * Where firings run. Omit (or `connected_host`) for the connected-host
   * behavior; `managed_sandbox` provisions a fresh sandbox each fire and must
   * NOT be combined with `hostId`. Its workspace is an optional repository URL.
   */
  executionTarget?: ScheduledTaskExecutionTarget;
  /** File every fired session into this existing project. */
  projectId?: string | null;
  /**
   * Create the automation from this session: the server copies it into the
   * automation's project, and every run starts a new
   * session from that copy. `prompt` then holds only additional instructions
   * and may be empty. The created task's `sourceSessionId` is the copy's id.
   */
  sourceSessionId?: string;
}

/**
 * Body for `PATCH /v1/scheduled-tasks/{id}`. Every field is optional; only the
 * fields present are changed. The server rejects nulling an already-set
 * `workspace` / `hostId` — send a new value or leave the field unset.
 */
export interface UpdateScheduledTaskInput {
  name?: string;
  prompt?: string;
  rrule?: string;
  /** Replaces the task's event trigger; a task with one takes no `rrule`. */
  triggerConfig?: OmnigentEventTriggerConfig;
  /**
   * Rebind the task to a different agent, switching the harness its future
   * firings run. The server clears `modelOverride` / `reasoningEffort` /
   * `permissionMode` on a switch (a model id is provider-bound, permission mode
   * is Claude-only) unless the same PATCH resends them.
   */
  agentId?: string;
  timezone?: string;
  modelOverride?: string | null;
  reasoningEffort?: string | null;
  permissionMode?: string | null;
  /** Omit to preserve the cost limit; null removes it for future runs. */
  maxCostUsd?: number | null;
  /** Applies to sessions started afterward; existing sessions keep their mute preference. */
  notifications?: boolean;
  maxRetries?: number;
  overlapMode?: ScheduledTaskOverlapMode;
  /** Replaces the MCP services; `[]` clears them. */
  mcpServices?: string[];
  /** Replaces the policies; `[]` clears them. */
  policies?: ScheduledTaskPolicy[];
  sessionMode?: ScheduledTaskSessionMode;
  /** `null` makes a `"continue"` task's next run start the session later runs continue. */
  sessionId?: string | null;
  /** Host directory or sandbox repository; null restores a sandbox provider's default. */
  workspace?: string | null;
  baseBranch?: string | null;
  hostId?: string;
  /**
   * Switch where firings run. `managed_sandbox` clears any pinned host; do not
   * also set `hostId` in the same update. Changing targets clears the previous
   * workspace unless a replacement is supplied.
   */
  executionTarget?: ScheduledTaskExecutionTarget;
  state?: ScheduledTaskState;
  /** Run this saved workflow from now on; `null` stops running one and needs a `prompt`. */
  workflowId?: string | null;
  /** New specifics for each run of the task's saved workflow; `null` clears them. */
  workflowDetails?: string | null;
  /** File future fired sessions into this existing project; `null` unfiles them. */
  projectId?: string | null;
}

/** Wire shape of a task row (snake_case), matching `_to_response`. */
interface ScheduledTaskWire {
  managed_by?: ScheduledTaskManagedBy | null;
  id: string;
  name: string;
  prompt: string;
  rrule: string | null;
  // Absent on servers that predate event triggers.
  trigger_config?: Record<string, unknown> | null;
  owner_user_id: string | null;
  agent_id: string;
  timezone: string;
  created_at: number;
  updated_at: number;
  model_override: string | null;
  reasoning_effort: string | null;
  permission_mode: string | null;
  max_cost_usd?: number | null;
  // Absent on servers that predate the automation notifications setting.
  notifications?: boolean;
  // Absent on servers that predate retries.
  max_retries?: number;
  overlap_mode?: ScheduledTaskOverlapMode;
  mcp_services?: string[];
  // Absent on servers that predate automation policies.
  policies?: ScheduledTaskPolicyWire[];
  session_mode?: ScheduledTaskSessionMode;
  session_id?: string | null;
  workspace: string | null;
  base_branch?: string | null;
  host_id: string | null;
  execution_target: ScheduledTaskExecutionTarget;
  // Absent on servers that predate task projects.
  project_id?: string | null;
  source_session_id?: string | null;
  // Absent on servers that don't store the saved workflow a task runs.
  workflow_id?: string | null;
  workflow_details?: string | null;
  state: ScheduledTaskState;
  last_run_at: number | null;
  last_run_status: ScheduledTaskRunStatus | null;
  // Absent on servers that predate it.
  last_run_error_code?: string | null;
  last_run_conversation_id: string | null;
  next_run_at: string | null;
  // Absent on servers that predate sharing automations.
  viewer_role?: ScheduledTaskViewerRole;
  owner_display_name?: string | null;
  // Absent on servers that predate it.
  shareable?: boolean;
  // Absent unless the server tracks access for this automation (see ScheduledTask).
  last_accessed_at?: number | null;
}

/** Wire shape of a run row (snake_case), matching `_run_to_response`. */
interface ScheduledTaskRunWire {
  session_cost_usd?: number | null;
  conversation_pending_approvals?: number;
  id: string;
  scheduled_task_id: string;
  status: ScheduledTaskRunStatus;
  scheduled_at: number;
  conversation_id: string | null;
  fired_at: number | null;
  finished_at: number | null;
  error_code: string | null;
  // Absent on servers that predate retries.
  retry_attempt?: number;
  error_detail?: string | null;
  conversation_updated_at: number | null;
  conversation_status: string | null;
  viewer_last_seen: number | null;
  viewer_unread: boolean | null;
}

/**
 * A typed HTTP error carrying the server's machine-readable `code`, so callers
 * can branch on the failure kind (e.g. `invalid_input` for a bad RRULE) rather
 * than string-matching the message. Mirrors `ApiError` in `sessionsApi.ts`;
 * kept local so this module has no cross-import on the sessions client.
 */
export class ScheduledTaskApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  constructor(message: string, status: number, code: string | null) {
    super(message);
    this.name = "ScheduledTaskApiError";
    this.status = status;
    this.code = code;
  }
}

/**
 * Build a {@link ScheduledTaskApiError} from a non-OK response, preferring the
 * server's `error.message` / `error.code` (the `OmnigentError` shape) over the
 * bare status line.
 */
async function errorFromResponse(res: Response): Promise<ScheduledTaskApiError> {
  let message = `${res.status} ${res.statusText}`;
  let code: string | null = null;
  try {
    const body = (await res.json()) as { error?: { code?: string; message?: string } };
    if (body.error?.message) message = body.error.message;
    if (body.error?.code) code = body.error.code;
  } catch {
    // Non-JSON / empty body — keep the status-line fallback.
  }
  return new ScheduledTaskApiError(message, res.status, code);
}

async function readJsonOrThrow<T>(res: Response): Promise<T> {
  if (!res.ok) throw await errorFromResponse(res);
  return (await res.json()) as T;
}

// The codes a repeating automation's run is skipped with while its host is offline.
const HOST_OFFLINE_ERROR_CODES: ReadonlySet<string> = new Set(["host_offline", "no_online_host"]);

/** Whether the task's last run was skipped because its host was offline. */
export function lastRunSkippedForOfflineHost(
  task: Pick<ScheduledTask, "lastRunStatus" | "lastRunErrorCode">,
): boolean {
  return (
    task.lastRunStatus === "skipped" && HOST_OFFLINE_ERROR_CODES.has(task.lastRunErrorCode ?? "")
  );
}

function taskFromWire(wire: ScheduledTaskWire): ScheduledTask {
  return {
    id: wire.id,
    name: wire.name,
    prompt: wire.prompt,
    rrule: wire.rrule,
    triggerConfig: omnigentEventTriggerFromWire(wire.trigger_config),
    ownerUserId: wire.owner_user_id,
    managedBy:
      wire.managed_by != null &&
      wire.managed_by.kind !== "slack_binding" &&
      wire.managed_by.kind !== "connection_rule"
        ? { kind: "unverified" }
        : wire.managed_by,
    agentId: wire.agent_id,
    timezone: wire.timezone,
    createdAt: wire.created_at,
    updatedAt: wire.updated_at,
    modelOverride: wire.model_override,
    reasoningEffort: wire.reasoning_effort,
    permissionMode: wire.permission_mode,
    maxCostUsd: wire.max_cost_usd ?? null,
    notifications: wire.notifications !== false,
    maxRetries: wire.max_retries ?? 0,
    overlapMode: wire.overlap_mode ?? "allow",
    mcpServices: wire.mcp_services ?? [],
    policies: (wire.policies ?? []).map(policyFromWire),
    sessionMode: wire.session_mode ?? "new",
    sessionId: wire.session_id ?? null,
    workspace: wire.workspace,
    baseBranch: wire.base_branch ?? null,
    hostId: wire.host_id,
    executionTarget: wire.execution_target,
    projectId: wire.project_id ?? null,
    sourceSessionId: wire.source_session_id ?? null,
    workflowId: wire.workflow_id ?? null,
    workflowDetails: wire.workflow_details ?? null,
    state: wire.state,
    lastRunAt: wire.last_run_at,
    lastRunStatus: wire.last_run_status,
    lastRunErrorCode: wire.last_run_error_code ?? null,
    lastRunConversationId: wire.last_run_conversation_id,
    nextRunAt: wire.next_run_at,
    viewerRole: wire.viewer_role ?? "owner",
    ownerDisplayName: wire.owner_display_name ?? null,
    shareable: wire.shareable ?? true,
    // Passed through unchanged: omitted stays `undefined`, so a server that doesn't track
    // access is never mistaken for one whose automation has never been opened.
    lastAccessedAt: wire.last_accessed_at,
  };
}

function runFromWire(wire: ScheduledTaskRunWire): ScheduledTaskRun {
  return {
    sessionCostUsd: wire.session_cost_usd ?? null,
    conversationPendingApprovals: wire.conversation_pending_approvals ?? 0,
    id: wire.id,
    scheduledTaskId: wire.scheduled_task_id,
    status: wire.status,
    scheduledAt: wire.scheduled_at,
    conversationId: wire.conversation_id,
    firedAt: wire.fired_at,
    finishedAt: wire.finished_at,
    errorCode: wire.error_code,
    retryAttempt: wire.retry_attempt ?? 0,
    errorDetail: wire.error_detail ?? null,
    conversationUpdatedAt: wire.conversation_updated_at ?? null,
    conversationStatus: wire.conversation_status ?? null,
    viewerLastSeen: wire.viewer_last_seen ?? null,
    viewerUnread: wire.viewer_unread ?? null,
  };
}

/** List the caller's scheduled tasks (owner-scoped server-side). */
export async function listScheduledTasks(): Promise<ScheduledTask[]> {
  const res = await authenticatedFetch("/v1/scheduled-tasks");
  const body = await readJsonOrThrow<{ scheduled_tasks: ScheduledTaskWire[] }>(res);
  return (body.scheduled_tasks ?? []).map(taskFromWire);
}

/** One page of the automations other users shared with the caller. */
export interface SharedScheduledTasksPage {
  tasks: ScheduledTask[];
  /** Cursor for the next page, or `null` on the last; a page can be short while it is set. */
  nextCursor: string | null;
}

/** Page size for {@link listSharedScheduledTasks}; the server allows up to 100. */
export const SHARED_SCHEDULED_TASKS_PAGE_SIZE = 50;

/**
 * List one page of the automations shared with the caller, directly or through a
 * group, ordered by ID. Each task's `viewerRole` is `"viewer"`.
 *
 * @param after - The previous page's `nextCursor`, or `null` for the first page.
 * @param signal - Cancels the page when its list refresh is abandoned.
 */
export async function listSharedScheduledTasks(
  after: string | null,
  signal?: AbortSignal,
  projectId?: string,
): Promise<SharedScheduledTasksPage> {
  const params = new URLSearchParams({ limit: String(SHARED_SCHEDULED_TASKS_PAGE_SIZE) });
  if (after !== null) params.set("after", after);
  if (projectId !== undefined) params.set("project_id", projectId);
  const res = await authenticatedFetch(`/v1/scheduled-tasks/shared?${params}`, { signal });
  const body = await readJsonOrThrow<{
    scheduled_tasks?: ScheduledTaskWire[];
    next_cursor?: string | null;
  }>(res);
  return {
    tasks: (body.scheduled_tasks ?? []).map(taskFromWire),
    nextCursor: body.next_cursor ?? null,
  };
}

/**
 * Record that the caller opened an automation, which the server's stale-automation tips
 * read. Only the owner's access counts: the server answers 404 otherwise.
 */
export async function recordScheduledTaskAccess(
  id: string,
): Promise<{ lastAccessedAt: number | null }> {
  const res = await authenticatedFetch(`/v1/scheduled-tasks/${encodeURIComponent(id)}/access`, {
    method: "POST",
  });
  const body = await readJsonOrThrow<{ last_accessed_at: number | null }>(res);
  return { lastAccessedAt: body.last_accessed_at };
}

/** Fetch a scheduled task the caller owns or that is shared with them (404 otherwise). */
export async function getScheduledTask(id: string): Promise<ScheduledTask> {
  const res = await authenticatedFetch(`/v1/scheduled-tasks/${encodeURIComponent(id)}`);
  return taskFromWire(await readJsonOrThrow<ScheduledTaskWire>(res));
}

/** List a task's run history, most-recent-first (404 unless owned or shared). */
export async function listScheduledTaskRuns(id: string): Promise<ScheduledTaskRun[]> {
  const res = await authenticatedFetch(`/v1/scheduled-tasks/${encodeURIComponent(id)}/runs`);
  const body = await readJsonOrThrow<{ runs: ScheduledTaskRunWire[] }>(res);
  return (body.runs ?? []).map(runFromWire);
}

/** The outcomes a task's run counts are split by, in the order its chart stacks them. */
export const RUN_OUTCOMES = ["succeeded", "failed", "skipped", "inProgress"] as const;

/** How a run ended; `inProgress` covers a run that is queued, starting or running. */
export type ScheduledTaskRunOutcome = (typeof RUN_OUTCOMES)[number];

/** How many of a task's runs were scheduled on one day, by outcome. */
export type ScheduledTaskRunStatsDay = Record<ScheduledTaskRunOutcome, number> & {
  /** The day as an ISO date, e.g. `2026-11-04`, in the stats' timezone. */
  date: string;
};

/** A task's runs per day over a range of days ending today, oldest day first. */
export interface ScheduledTaskRunStats {
  /** The IANA timezone the days are in. */
  timezone: string;
  /** One entry per day in the range, including days without runs. */
  days: ScheduledTaskRunStatsDay[];
  /**
   * The range holds more runs than the server counts in one read. `days` then
   * starts at the oldest run counted, and that day is counted in part.
   */
  truncated: boolean;
}

interface ScheduledTaskRunStatsWire {
  timezone: string;
  days: {
    date: string;
    succeeded: number;
    failed: number;
    skipped: number;
    in_progress: number;
  }[];
  truncated?: boolean;
}

/**
 * Count a task's runs per day and outcome (404 unless owned or shared).
 *
 * @param days - How many calendar days to cover, today included.
 * @param timezone - The IANA timezone whose calendar days to count in.
 */
export async function getScheduledTaskRunStats(
  id: string,
  { days, timezone }: { days: number; timezone: string },
): Promise<ScheduledTaskRunStats> {
  const params = new URLSearchParams({ days: String(days), timezone });
  const res = await authenticatedFetch(
    `/v1/scheduled-tasks/${encodeURIComponent(id)}/run-stats?${params}`,
  );
  const body = await readJsonOrThrow<ScheduledTaskRunStatsWire>(res);
  return {
    timezone: body.timezone,
    days: (body.days ?? []).map((day) => ({
      date: day.date,
      succeeded: day.succeeded,
      failed: day.failed,
      skipped: day.skipped,
      inProgress: day.in_progress,
    })),
    truncated: body.truncated === true,
  };
}

/**
 * Whether a failed {@link getScheduledTaskRunStats} means the server doesn't
 * count runs: a server from before the route answers 404, and one whose store
 * can't count them answers 501.
 */
export function isRunStatsUnsupported(error: unknown): boolean {
  return error instanceof ScheduledTaskApiError && (error.status === 404 || error.status === 501);
}

/** The latest plan within a run: its steps and each step's newest status. */
export interface ScheduledTaskRunSteps {
  runId: string;
  planId: string | null;
  /** Graph ID, or latest legacy plan position; absent on older servers. */
  planGraphRevision?: string | number;
  isCurrent: boolean;
  /** The saved workflow the plan runs, when it named one. */
  workflowId: string | null;
  planName: string | null;
  steps: JournalPlanStep[];
  statuses: JournalEntry[];
}

/**
 * The plan steps of one page of a task's runs, most recent first, paged like
 * {@link listScheduledTaskRuns}. Runs that wrote no plan are left out.
 *
 * @param after - The ID of the run before the page, e.g. the previous page's last.
 */
export async function listScheduledTaskRunSteps(
  id: string,
  { limit, after }: { limit: number; after?: string },
): Promise<ScheduledTaskRunSteps[]> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (after) params.set("after", after);
  const res = await authenticatedFetch(
    `/v1/scheduled-tasks/${encodeURIComponent(id)}/run-steps?${params}`,
  );
  const body = await readJsonOrThrow<{
    runs?: {
      run_id: string;
      plan_id?: string;
      plan_graph_revision?: string | number | null;
      is_current?: boolean;
      workflow_id: string | null;
      plan_name?: string | null;
      steps: JournalPlanStep[];
      statuses: JournalEntry[];
    }[];
  }>(res);
  return (body.runs ?? []).map((run) => ({
    runId: run.run_id,
    planId: run.plan_id ?? null,
    planGraphRevision: run.plan_graph_revision ?? undefined,
    isCurrent: run.is_current === true,
    workflowId: run.workflow_id,
    planName: run.plan_name ?? null,
    steps: run.steps,
    statuses: run.statuses,
  }));
}

/** One PR a run created or worked on, as the server stores it. */
export interface ScheduledTaskRunPullRequest {
  url: string;
  /** Git provider id, e.g. "github". */
  provider: string;
  provider_display?: GitProviderDisplay | null;
  /** Base repository, e.g. "owner/repo". */
  repository: string;
  number: number;
  title?: string | null;
  relationship: "created" | "worked_on" | "attached" | "inferred";
  /** "OPEN" | "MERGED" | "CLOSED" as the host last fetched it; null until it did. */
  state?: string | null;
  is_draft?: boolean;
  /** Epoch seconds of that fetch, or null. */
  state_checked_at?: number | null;
}

/** The PRs one run created or worked on, with the state each host last fetched. */
export interface ScheduledTaskRunPullRequests {
  runId: string;
  pullRequests: ScheduledTaskRunPullRequest[];
}

/** One page of runs' PRs. */
export interface ScheduledTaskRunPullRequestsPage {
  runs: ScheduledTaskRunPullRequests[];
  /** The server started refreshing a session on the page, so a later read may show more. */
  refreshPending: boolean;
}

/**
 * The PRs of one page of a task's runs, most recent first, paged like
 * {@link listScheduledTaskRuns}. Runs without PRs are left out.
 *
 * @param after - The ID of the run before the page, e.g. the previous page's last.
 */
export async function listScheduledTaskRunPullRequests(
  id: string,
  { limit, after }: { limit: number; after?: string },
): Promise<ScheduledTaskRunPullRequestsPage> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (after) params.set("after", after);
  const res = await authenticatedFetch(
    `/v1/scheduled-tasks/${encodeURIComponent(id)}/run-pull-requests?${params}`,
  );
  const body = await readJsonOrThrow<{
    runs?: { run_id: string; pull_requests?: ScheduledTaskRunPullRequest[] }[];
    refresh_pending?: boolean;
  }>(res);
  return {
    runs: (body.runs ?? []).map((run) => ({
      runId: run.run_id,
      pullRequests: run.pull_requests ?? [],
    })),
    refreshPending: body.refresh_pending === true,
  };
}

/**
 * Create a scheduled task. Only the fields the user actually set are sent, so
 * the server applies its own defaults (`timezone` → UTC) and the optional
 * host/workspace pair is omitted entirely when unset (server resolves the
 * connected host at fire time).
 */
export async function createScheduledTask(input: CreateScheduledTaskInput): Promise<ScheduledTask> {
  const body: Record<string, unknown> = {
    name: input.name,
    agent_id: input.agentId,
  };
  if (input.triggerConfig !== undefined) body.trigger_config = input.triggerConfig;
  else if (input.rrule !== undefined) body.rrule = input.rrule;
  if (input.prompt !== undefined) body.prompt = input.prompt;
  if (input.workflowId) body.workflow_id = input.workflowId;
  if (input.workflowDetails) body.workflow_details = input.workflowDetails;
  if (input.timezone !== undefined) body.timezone = input.timezone;
  if (input.modelOverride != null) body.model_override = input.modelOverride;
  if (input.reasoningEffort != null) body.reasoning_effort = input.reasoningEffort;
  if (input.permissionMode != null) body.permission_mode = input.permissionMode;
  if (input.maxCostUsd != null) body.max_cost_usd = input.maxCostUsd;
  if (input.notifications === false) body.notifications = false;
  // Sent whenever it is given, 0 included, so the server doesn't pick its own default.
  if (input.maxRetries !== undefined) body.max_retries = input.maxRetries;
  // Only sent when not the default, so a server without the field still accepts the create.
  if (input.overlapMode !== undefined && input.overlapMode !== "allow") {
    body.overlap_mode = input.overlapMode;
  }
  if (input.mcpServices?.length) body.mcp_services = input.mcpServices;
  // Only sent when there are some, so a server without the field still accepts the create.
  if (input.policies?.length) body.policies = input.policies.map(policyToWire);
  if (input.sessionMode !== undefined) body.session_mode = input.sessionMode;
  if (input.baseBranch !== undefined) body.base_branch = input.baseBranch;
  if (input.workspace != null) body.workspace = input.workspace;
  if (input.hostId != null) body.host_id = input.hostId;
  if (input.executionTarget !== undefined) body.execution_target = input.executionTarget;
  if (input.projectId != null) body.project_id = input.projectId;
  if (input.sourceSessionId != null) body.source_session_id = input.sourceSessionId;
  const templateId = input.templateId ?? "custom";
  const interaction = startTimedInteraction("create_scheduled_task", undefined, templateId);
  try {
    const res = await authenticatedFetch("/v1/scheduled-tasks", {
      method: "POST",
      retryRateLimited: true,
      headers: {
        "Content-Type": "application/json",
        "x-omnigent-automation-source": "ui",
        "x-omnigent-automation-template": templateId,
        // The source copy takes its browser tools mode from this request.
        ...browserAgentToolsRequestHeaders(),
      },
      body: JSON.stringify(body),
    });
    const task = taskFromWire(await readJsonOrThrow<ScheduledTaskWire>(res));
    interaction.complete();
    return task;
  } catch (error) {
    interaction.fail();
    throw error;
  }
}

/**
 * Record the browser's IANA zone as the caller's default for tasks created
 * with an explicit default-zone request. Skipped when the zone is unknown, so a
 * UTC fallback never replaces another device's zone. Failures are ignored.
 */
export async function reportLocalTimezone(): Promise<void> {
  const timezone = resolvedLocalTimezone();
  if (timezone === null) return;
  try {
    await authenticatedFetch("/v1/scheduled-tasks/default-timezone", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ timezone }),
    });
  } catch {
    // The next app load retries.
  }
}

/**
 * Update mutable fields of a task (pause/reactivate/rename/reschedule). Only
 * the keys present in `input` are sent, matching the server's
 * `exclude_unset` semantics.
 */
export async function updateScheduledTask(
  id: string,
  input: UpdateScheduledTaskInput,
): Promise<ScheduledTask> {
  const body: Record<string, unknown> = {};
  if (input.name !== undefined) body.name = input.name;
  if (input.prompt !== undefined) body.prompt = input.prompt;
  if (input.triggerConfig !== undefined) body.trigger_config = input.triggerConfig;
  else if (input.rrule !== undefined) body.rrule = input.rrule;
  if (input.agentId !== undefined) body.agent_id = input.agentId;
  if (input.timezone !== undefined) body.timezone = input.timezone;
  if (input.modelOverride !== undefined) body.model_override = input.modelOverride;
  if (input.reasoningEffort !== undefined) body.reasoning_effort = input.reasoningEffort;
  if (input.permissionMode !== undefined) body.permission_mode = input.permissionMode;
  if (input.maxCostUsd !== undefined) body.max_cost_usd = input.maxCostUsd;
  if (input.notifications !== undefined) body.notifications = input.notifications;
  if (input.maxRetries !== undefined) body.max_retries = input.maxRetries;
  if (input.overlapMode !== undefined) body.overlap_mode = input.overlapMode;
  if (input.mcpServices !== undefined) body.mcp_services = input.mcpServices;
  if (input.policies !== undefined) body.policies = input.policies.map(policyToWire);
  if (input.sessionMode !== undefined) body.session_mode = input.sessionMode;
  if (input.baseBranch !== undefined) body.base_branch = input.baseBranch;
  if (input.sessionId !== undefined) body.session_id = input.sessionId;
  if (input.workspace !== undefined) body.workspace = input.workspace;
  if (input.hostId !== undefined) body.host_id = input.hostId;
  if (input.executionTarget !== undefined) body.execution_target = input.executionTarget;
  if (input.state !== undefined) body.state = input.state;
  if (input.workflowId !== undefined) body.workflow_id = input.workflowId;
  if (input.workflowDetails !== undefined) body.workflow_details = input.workflowDetails;
  if (input.projectId !== undefined) body.project_id = input.projectId;
  const res = await authenticatedFetch(`/v1/scheduled-tasks/${encodeURIComponent(id)}`, {
    method: "PATCH",
    // Pause and resume replace one state: they retry, and a newer one supersedes a refused one
    // still retrying. An edit sets many fields with no one key, so it fails visibly, as before.
    ...(Object.keys(body).length === 1 && "state" in body
      ? { retryRateLimited: true, replaces: `scheduled-task:${id}:state` }
      : {}),
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return taskFromWire(await readJsonOrThrow<ScheduledTaskWire>(res));
}

/**
 * Create a copy of an automation, under a new ID, with its settings and schedule but
 * none of its runs. The copy is paused when the original is; otherwise both run.
 */
export async function cloneScheduledTask(
  task: Pick<ScheduledTask, "id" | "hostId">,
): Promise<ScheduledTask> {
  const res = await authenticatedFetch(`/v1/scheduled-tasks/${encodeURIComponent(task.id)}/clone`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-omnigent-automation-source": "ui",
      // A copied source session takes its browser tools mode from this request.
      ...browserAgentToolsRequestHeaders(),
    },
    // The create checks the original's host over its tunnel, so the request
    // routes to that host's replica by this host_id.
    body: JSON.stringify(task.hostId ? { host_id: task.hostId } : {}),
  });
  return taskFromWire(await readJsonOrThrow<ScheduledTaskWire>(res));
}

/** The toast after a clone: what the copy is, and what's left to do. */
export function cloneCreatedMessage(clone: Pick<ScheduledTask, "state" | "nextRunAt">): string {
  if (clone.state === "paused") return "Automation cloned. The copy is paused like the original.";
  // An active copy is always armed, so no next run means a finite schedule ran out.
  if (clone.nextRunAt === null) return "Automation cloned. Its schedule has no runs left.";
  return "Automation cloned. Pause or delete the original so they don't both run.";
}

/** The toast when a clone fails, with the server's reason when it gave one. */
export function cloneFailedMessage(err: unknown): string {
  return err instanceof ScheduledTaskApiError && err.status < 500
    ? `Couldn't clone the automation: ${err.message}`
    : "Couldn't clone the automation";
}

/** Delete a task so it no longer fires. */
export async function deleteScheduledTask(id: string): Promise<void> {
  const res = await authenticatedFetch(`/v1/scheduled-tasks/${encodeURIComponent(id)}`, {
    method: "DELETE",
    retryRateLimited: true,
  });
  if (!res.ok) throw await errorFromResponse(res);
}

/**
 * Trigger an immediate ("run now") fire of a task. A manual override that
 * reuses the server's shared fire path; paused tasks are runnable. The server
 * responds `202 Accepted` with the queued run ID, or no run ID on older servers.
 * Callers refresh the list and runs queries for its status. A `409` (already
 * in flight) surfaces as a {@link ScheduledTaskApiError}.
 */
export async function runScheduledTaskNow(id: string): Promise<string | null> {
  const res = await authenticatedFetch(`/v1/scheduled-tasks/${encodeURIComponent(id)}/run`, {
    method: "POST",
    retryRateLimited: true,
  });
  if (!res.ok) throw await errorFromResponse(res);
  const body = (await res.json()) as { run_id?: string };
  return body.run_id ?? null;
}

/** Latest failed run from an automation without a session Inbox entry. */
interface AutomationFailureWire {
  task_id: string;
  task_name: string;
  run_id: string;
  scheduled_at: number;
  finished_at: number | null;
  error_code: string | null;
  /** The agent's one-line reason, for a failure it reported. Absent from older servers. */
  reason?: string | null;
}

export interface AutomationFailure {
  taskId: string;
  taskName: string;
  runId: string;
  scheduledAt: number;
  finishedAt: number | null;
  errorCode: string | null;
  /** The agent's one-line reason, for a failure it reported. */
  reason?: string | null;
}

export interface AutomationFailurePage {
  data: AutomationFailure[];
  nextCursor: string | null;
}

function failureFromWire(wire: AutomationFailureWire): AutomationFailure {
  return {
    taskId: wire.task_id,
    taskName: wire.task_name,
    runId: wire.run_id,
    scheduledAt: wire.scheduled_at,
    finishedAt: wire.finished_at,
    errorCode: wire.error_code,
    reason: wire.reason ?? null,
  };
}

const AUTOMATION_INBOX_PAGE_SIZE = 50;

/** Pages over owned tasks; an empty result can still have a continuation. */
export async function listAutomationFailures(after: string | null): Promise<AutomationFailurePage> {
  const params = new URLSearchParams({ limit: String(AUTOMATION_INBOX_PAGE_SIZE) });
  if (after !== null) params.set("after", after);
  const response = await authenticatedFetch(`/v1/scheduled-tasks/inbox?${params}`);
  const page = await readJsonOrThrow<{
    data: AutomationFailureWire[];
    next_cursor: string | null;
  }>(response);
  return { data: page.data.map(failureFromWire), nextCursor: page.next_cursor };
}
