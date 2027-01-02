import type { SandboxProfile } from "./sandboxProfilesApi";
// Typed client for the four `/v1/sessions` endpoints introduced in
// commit `e64a490` ("Migrate session ↔ client interactions to
// /v1/sessions"). Mirrors `omnigent/server/routes/sessions.py`.
//
// All requests go through the existing Vite `/v1` proxy
// (`web/vite.config.ts`) so no proxy changes are needed when this
// module starts being used.
//
// Naming: TS surface is camelCase; the wire is snake_case. The
// helpers below convert at the boundary so callers never see raw
// wire fields.

import {
  isFunctionCallItem,
  isFunctionCallOutputItem,
  isMessageItem,
  type ConversationItem,
  type FunctionCallOutputItem,
} from "./conversationItems";
import { MARKED_JOURNAL_WRITES } from "./taskActivity";
import { FILE_EDIT_TOOL_NAMES } from "./toolEditDiff";
import { splitToolName } from "./toolTitle";
import type { SideChatModelSettings } from "./sideChat";
import type { MessageContentBlock } from "./blocks";
import type { McpServerStartup } from "./events";
import { authenticatedFetch } from "./identity";
import { ApiError, apiErrorFromResponse, WRONG_REPLICA_CODE } from "./apiError";
import { isAndroidShell, isElectronShell, isIOSShell } from "@/lib/nativeBridge";
import { sessionRoutingHostId, setSessionHost, setSessionParent } from "./sessionHost";
import { backgroundSessionTitlesRequestHeaders } from "./backgroundSessionTitlesPreferences";
import { browserAgentToolsRequestHeaders } from "@/components/BrowserPane/agentTools/preferences";
import { timezoneRequestHeaders } from "./timezones";
import { parseBackgroundTasks } from "./sse";
import { muteReadMarker, reconcileMuteLabel } from "./sessionMute";
import type {
  BackgroundTaskInfo,
  ModelUsage,
  NativeModelOption,
  NestedSessionItem,
  PendingInput,
  SandboxStatus,
  Session,
  SessionEventInput,
  SessionFamily,
  SessionItem,
  SessionStatus,
} from "./types";

/** Returns the client surface label for the X-Omnigent-Client telemetry header. */
function getClientSurface(): string {
  if (isElectronShell()) return "desktop";
  if (isIOSShell()) return "ios";
  if (isAndroidShell()) return "android";
  return "web";
}

/**
 * MCP-shape elicitation response, used as the `result` argument to
 * `approve`. Mirrors MCP's `ElicitResult` (`action` + optional
 * `content`). The route layer validates the merged payload in
 * `_dispatch_approval`.
 */
export interface ElicitResult {
  action: "accept" | "decline" | "cancel";
  content?: Record<string, unknown>;
  _meta?: Record<string, unknown>;
}

/** Response body of `POST /v1/sessions/{id}/events` (202 Accepted). */
export interface PostEventResponse {
  /** True for item-typed events (persisted); false for interrupt / approval. */
  queued: boolean;
  alreadyAnswered?: boolean;
  /**
   * Store-assigned conversation item id for item-typed events.
   * Matches `session.input.consumed.data.item_id`; absent for
   * interrupt / approval events, which are not persisted as items.
   */
  itemId?: string;
  /** True when a policy denied the input. The server published the
   *  denial text via SSE but did not start a turn or persist the
   *  user message, so no `session.input.consumed` will follow. */
  denied?: boolean;
  /** True when the session could not take the message: its harness cannot
   *  start (a native terminal or runner failed to launch, or the host refused
   *  the launch), so the message was consumed into a failed turn and nothing
   *  will deliver it. `reason` says why. */
  rejected?: boolean;
  /** Why the input was denied or rejected, for the user. */
  reason?: string;
  /**
   * Server-assigned pending-input id for a native-terminal web
   * message, e.g. ``"pending_a1b2c3"``. It identifies the snapshot's
   * replayed pending-input bubble on rebind and is the
   * `clearedPendingId` the consume event carries to drop it. A client
   * *may* adopt it onto its live optimistic bubble for id-based dedupe;
   * this store deliberately does NOT (it keeps the client temp id for
   * React-key stability and relies on `stableKey` + FIFO matching), so
   * adoption is optional. Absent for non-native messages and non-message
   * events.
   */
  pendingId?: string;
  /** True only when retry performed a usable runner or terminal recovery. */
  recovered?: boolean;
  /** Machine-readable recovery outcome for retry_session control events. */
  recovery?: "already_connected" | "native_terminal_ready" | "runner_relaunched";
  /** The session a claude-sdk `clear` continued in; absent for other events. */
  sessionId?: string;
}

/**
 * Wire shape of `ModelUsage` from `omnigent/server/schemas.py` — one
 * per-model entry in `usage_by_model`. Snake-case; converted to the
 * camelCase `ModelUsage` type at the parse boundary. Every field is
 * optional (absent when that bucket was not recorded for the model).
 */
interface ModelUsageWire {
  input_tokens?: number | null;
  output_tokens?: number | null;
  total_tokens?: number | null;
  cache_read_input_tokens?: number | null;
  cache_creation_input_tokens?: number | null;
  total_cost_usd?: number | null;
}

/**
 * Wire shape of `SessionResponse` from
 * `omnigent/server/schemas.py`. Snake-case; converted to the
 * camelCase `Session` type at the parse boundary.
 */
interface SessionResponseWire {
  family?: SessionFamily | null;
  sandbox_profile?: SandboxProfile | null;
  id: string;
  agent_id: string;
  /** Human-readable name of the bound agent, e.g. ``"research-agent"``. */
  agent_name?: string | null;
  runner_id?: string | null;
  /**
   * Host that launched (or should launch) the runner, e.g. ``"host_a1b2"``.
   * ``null`` for CLI/local sessions with no host. Needed so a
   * directly-opened (off-sidebar / child) session can still derive its
   * open-session liveness — the sidebar row (`Conversation`) is the only
   * other carrier and it's absent for those.
   */
  host_id?: string | null;
  runner_online?: boolean | null;
  host_online?: boolean | null;
  /**
   * Whether this session is bound to a dormant managed host the server can
   * wake in place (its sandbox provider supports resume). Read only when the
   * host is offline, to tell a recoverable "asleep" state (send a message —
   * the server resumes the sandbox) from the terminal host_offline dead-end.
   * Absent/`false` for non-managed/non-resumable hosts.
   */
  host_resumable?: boolean;
  /**
   * Whether the session is archived. The snapshot is the only carrier for a
   * session opened directly by URL — the default list request excludes
   * archived rows. Absent/`false` for active sessions.
   */
  archived?: boolean;
  status: SessionStatus;
  /**
   * Background shells (claude-native) still running as of the last status
   * edge, so a reload re-shows "N background tasks still running" after the session
   * has settled to ``"idle"``. Absent/0 when none are tracked.
   */
  background_task_count?: number | null;
  /**
   * Per-shell detail behind `background_task_count`, so a reload can restore
   * it. Absent when none are tracked.
   */
  background_tasks?: BackgroundTaskInfo[] | null;
  /**
   * Background agents a finished claude-native turn left running, while the
   * session waits on them. `status` still reads ``"running"`` then, for older
   * headless clients; {@link sessionFromWire} reads the pair as ``"waiting"``.
   * Absent otherwise.
   */
  background_agents?: BackgroundTaskInfo[] | null;
  /**
   * The turn has ended while the session waits on background work, such as
   * sub-agents or workers it started; `status` still reads ``"running"``.
   * Absent on older servers.
   */
  waiting?: boolean;
  created_at: number;
  /** Unix seconds of the last persisted change; absent on older servers. */
  updated_at?: number | null;
  /**
   * Human-readable session title, e.g. ``"researcher:auth"`` for a
   * sub-agent or a user-supplied string for a top-level session.
   * Optional on the wire (the server omits it when unset).
   */
  title?: string | null;
  labels?: Record<string, string>;
  project_id?: string | null;
  /** The session whose Workspace rail lists this one as a side chat. */
  side_chat_parent_id?: string | null;
  /** Whether the viewer may start side chats here; absent from older servers. */
  side_chat_allowed?: boolean | null;
  /** Canonical working directory; ``null`` when unbound. */
  workspace?: string | null;
  /**
   * Native-terminal CLI args the session launched with, e.g.
   * ``["--permission-mode", "plan"]``. Records only the LAUNCH flags —
   * a later mode switch is reflected in `labels`, not here.
   */
  terminal_launch_args?: string[] | null;
  /** Worktree branch; ``null`` when the session uses no worktree. */
  git_branch?: string | null;
  items?: SessionItem[];
  // `queued_items` is documented in `omnigent/server/API.md` but
  // is not on `SessionResponse` today (migration plan R5). Typed
  // optional so we read it forward-compatibly when added.
  queued_items?: SessionEventInput[];
  reasoning_effort?: string | null;
  llm_model?: string | null;
  /** Effective brain harness (override-aware), e.g. ``"claude-sdk"``. */
  harness?: string | null;
  model_override?: string | null;
  inference_configured?: boolean;
  inference_error?: string | null;
  /** Per-session cost-control switch; `null`/absent = spec default. */
  cost_control_mode_override?: "on" | "off" | null;
  /** Sub-agent routing switch; `null`/absent reads the same as `"off"` (Default). */
  subagent_routing_override?: "on" | "off" | null;
  /** Owner opt-in: view-level collaborators may browse workspace files. */
  share_workspace_files?: boolean;
  context_window?: number | null;
  last_total_tokens?: number | null;
  usage_included?: boolean;
  total_cost_usd?: number | null;
  /** `true` when the operator hides USD cost; clients clear any cached cost. */
  cost_hidden?: boolean | null;
  /**
   * Per-model breakdown of the same subtree usage, keyed by the raw harness
   * model id. Each value is a `ModelUsage` (the five token buckets + optional
   * `total_cost_usd`). Absent/`null` when no per-model usage was recorded.
   */
  usage_by_model?: Record<string, ModelUsageWire> | null;
  last_task_error?: {
    code: string;
    message: string;
    agent_name?: string;
    title?: string;
    cause?: string;
    remediation?: string;
    /** For `runner_rejected_event`: the persisted item the runner refused (newer servers). */
    item_id?: string;
  } | null;
  /**
   * Outstanding `response.elicitation_request` event dicts at the
   * moment the snapshot was built. The live SSE stream has no
   * replay, so a prompt emitted before the user opened the chat
   * would otherwise never render. Each entry is shaped like the
   * SSE event the chat would have received live — same fields the
   * `sse.ts` parser already handles.
   */
  pending_elicitations?: Record<string, unknown>[];
  /**
   * Un-consumed web-composer user messages on native-terminal sessions
   * at snapshot time, each ``{pending_id, content}``. Replayed so a
   * client that posted then navigated away / rebound re-hydrates the
   * optimistic bubble. Empty for non-native sessions.
   */
  pending_inputs?: PendingInputWire[];
  /**
   * Saved startup messages that were never delivered, same shape as
   * ``pending_inputs``. Absent on servers that predate it.
   */
  failed_inputs?: PendingInputWire[];
  /**
   * Numeric permission level (1=read, 2=edit, 3=manage, 4=owner) the
   * authenticated user holds on this session. Optional on the wire
   * because the server omits it when permissions are disabled
   * entirely, and absent on older recorded fixtures.
   */
  permission_level?: number | null;
  /**
   * Parent conversation id when this session is a sub-agent (child),
   * e.g. ``"conv_parent987"``. ``null`` (or absent on older fixtures)
   * for top-level sessions. Lets the UI distinguish a child from a
   * regular session without an extra request.
   */
  parent_session_id?: string | null;
  /**
   * For sub-agent (child) sessions, the sub-agent type name within
   * the parent's spec tree, e.g. ``"claude_code"``. ``null`` (or
   * absent) for top-level sessions.
   */
  sub_agent_name?: string | null;
  kind?: "default" | "sub_agent" | null;
  todos?: {
    content: string;
    status: "pending" | "in_progress" | "completed";
    activeForm: string;
  }[];
  /** Runner-owned model picker rows for native sessions. */
  model_options?: NativeModelOption[];
  side_chat_settings_supported?: boolean;
  /**
   * True while the runner is auto-creating a terminal-first session's
   * terminal. Drives the Terminal-pill spinner; absent on older
   * snapshots (treated as false).
   */
  terminal_pending?: boolean;
  /**
   * Managed-sandbox launch progress while the background launch is in
   * flight or has failed; absent/null otherwise. Mirrors
   * `omnigent.server.schemas.SandboxStatus`.
   */
  sandbox_status?: SandboxStatus | null;
  mcp_startup?: Record<string, McpServerStartup> | null;
  /**
   * Response id of the turn currently in flight, or absent/null when
   * idle. Lets a client reconnecting mid-turn reopen a streaming
   * `activeResponse` (the turn-start `running` SSE edge is not replayed).
   */
  active_response_id?: string | null;
}

interface SessionItemsResponseWire {
  object: "list";
  data: ConversationItem[];
  first_id: string | null;
  last_id: string | null;
  has_more: boolean;
}

/**
 * Default `fetchSessionItemsPage` size. The reconnect backfill pages with it:
 * a short disconnect gap usually fits in one small page. Opening a session
 * uses `INITIAL_WINDOW_ITEMS` and scroll-up uses `OLDER_HISTORY_PAGE_ITEMS`.
 */
export const SESSION_HISTORY_PAGE_SIZE = 20;

/**
 * Convert the snake-case `usage_by_model` wire map into the camelCase
 * `Record<string, ModelUsage>` the store/UI use, or `null` when absent.
 * A `null`/absent value (or `null` token bucket) maps to `null` on the
 * camelCase side so the UI omits that row.
 */
function usageByModelFromWire(
  wire: Record<string, ModelUsageWire> | null | undefined,
): Record<string, ModelUsage> | null {
  if (wire == null) return null;
  const out: Record<string, ModelUsage> = {};
  for (const [model, usage] of Object.entries(wire)) {
    out[model] = {
      inputTokens: usage.input_tokens ?? null,
      outputTokens: usage.output_tokens ?? null,
      totalTokens: usage.total_tokens ?? null,
      cacheReadInputTokens: usage.cache_read_input_tokens ?? null,
      cacheCreationInputTokens: usage.cache_creation_input_tokens ?? null,
      totalCostUsd: usage.total_cost_usd ?? null,
    };
  }
  return out;
}

interface PendingInputWire {
  pending_id: string;
  content: MessageContentBlock[];
  created_by?: string;
  preceding_item_ids?: string[];
  following_item_ids?: string[];
  origin?: string;
}

function pendingInputsFromWire(wire: PendingInputWire[] | undefined): PendingInput[] {
  return (wire ?? []).map((p) => ({
    pendingId: p.pending_id,
    content: p.content,
    ...(p.created_by !== undefined ? { createdBy: p.created_by } : {}),
    ...(p.preceding_item_ids !== undefined ? { precedingItemIds: p.preceding_item_ids } : {}),
    ...(p.following_item_ids !== undefined ? { followingItemIds: p.following_item_ids } : {}),
    ...(typeof p.origin === "string" ? { origin: p.origin } : {}),
  }));
}

/**
 * The snapshot's status as the live stream would report it. The server keeps
 * a waiting turn at ``"running"`` so released headless clients keep polling,
 * and marks it with ``waiting`` (and a claude-native wait's agents) beside it.
 */
function snapshotStatus(wire: SessionResponseWire): SessionStatus {
  const waitingOnAgents =
    Array.isArray(wire.background_agents) && wire.background_agents.length > 0;
  return wire.status === "running" && (wire.waiting === true || waitingOnAgents)
    ? "waiting"
    : wire.status;
}

function sessionFromWire(wire: SessionResponseWire): Session {
  // Record the session's host so slice-key routing (turn dispatch, terminal
  // attach) can pin to the replica holding that host's runner tunnel; a
  // sub-agent child inherits its parent's through the recorded parent link.
  setSessionHost(wire.id, sessionRoutingHostId(wire.host_id, wire.labels));
  setSessionParent(wire.id, wire.parent_session_id, wire.labels);
  return {
    id: wire.id,
    family: wire.family,
    agentId: wire.agent_id,
    agentName: wire.agent_name ?? null,
    runnerId: wire.runner_id,
    runnerOnline: wire.runner_online ?? undefined,
    hostId: wire.host_id ?? null,
    hostOnline: wire.host_online ?? undefined,
    hostResumable: wire.host_resumable ?? false,
    archived: wire.archived ?? false,
    status: snapshotStatus(wire),
    backgroundTaskCount: wire.background_task_count ?? undefined,
    backgroundTasks: parseBackgroundTasks(wire.background_tasks),
    backgroundAgents: parseBackgroundTasks(wire.background_agents),
    createdAt: wire.created_at,
    updatedAt: wire.updated_at ?? null,
    title: wire.title ?? null,
    labels: wire.labels,
    projectId: wire.project_id ?? null,
    sideChatParentId: wire.side_chat_parent_id ?? null,
    sideChatAllowed: wire.side_chat_allowed ?? null,
    workspace: wire.workspace ?? null,
    terminalLaunchArgs: wire.terminal_launch_args ?? null,
    gitBranch: wire.git_branch ?? null,
    items: wire.items ?? [],
    queuedItems: wire.queued_items,
    reasoningEffort: wire.reasoning_effort,
    llmModel: wire.llm_model,
    harness: wire.harness ?? null,
    modelOverride: wire.model_override,
    costControlModeOverride: wire.cost_control_mode_override,
    subagentRoutingOverride: wire.subagent_routing_override,
    shareWorkspaceFiles: wire.share_workspace_files ?? false,
    contextWindow: wire.context_window,
    lastTotalTokens: wire.last_total_tokens,
    usageIncluded: wire.usage_included ?? true,
    totalCostUsd: wire.total_cost_usd,
    costHidden: wire.cost_hidden === true,
    usageByModel: usageByModelFromWire(wire.usage_by_model),
    lastTaskError: wire.last_task_error,
    pendingElicitations: wire.pending_elicitations ?? [],
    pendingInputs: pendingInputsFromWire(wire.pending_inputs),
    failedInputs: pendingInputsFromWire(wire.failed_inputs),
    permissionLevel: wire.permission_level ?? null,
    parentSessionId: wire.parent_session_id ?? null,
    subAgentName: wire.sub_agent_name ?? null,
    kind: wire.kind === "sub_agent" ? "sub_agent" : "default",
    todos: wire.todos ?? [],
    codexModelOptions: wire.model_options ?? [],
    sideChatSettingsSupported: wire.side_chat_settings_supported === true,
    ...(wire.inference_configured !== undefined
      ? {
          inferenceConfigured: wire.inference_configured,
          inferenceError: wire.inference_error ?? null,
        }
      : {}),
    terminalPending: wire.terminal_pending ?? false,
    sandboxStatus: wire.sandbox_status ?? null,
    sandboxProfile: wire.sandbox_profile ?? null,
    mcpStartup: wire.mcp_startup ?? null,
    activeResponseId: wire.active_response_id ?? null,
  };
}

async function readJsonOrThrow<T>(res: Response): Promise<T> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as T;
}

export {
  ApiError,
  apiErrorFromResponse,
  parseRetryAfterMs,
  validationDetailMessage,
} from "./apiError";

function postEventResponseFromWire(wire: {
  queued: boolean;
  already_answered?: boolean;
  item_id?: string;
  denied?: boolean;
  rejected?: boolean;
  reason?: string;
  pending_id?: string;
  recovered?: boolean;
  recovery?: PostEventResponse["recovery"];
  session_id?: string;
}): PostEventResponse {
  return {
    queued: wire.queued,
    ...(wire.already_answered ? { alreadyAnswered: true } : {}),
    itemId: wire.item_id,
    denied: wire.denied,
    rejected: wire.rejected,
    reason: wire.reason,
    pendingId: wire.pending_id,
    recovered: wire.recovered,
    recovery: wire.recovery,
    sessionId: wire.session_id,
  };
}

/**
 * Create a session bound to an agent. Identifies the agent by its
 * durable `agent_id`, NOT name (route requirement; the legacy
 * `/v1/responses` flow accepted the agent name as `model`).
 *
 * `initialItems` is supported on the wire but web should pass
 * `[]` and post the first message through `postEvent` after binding
 * the live stream — see migration plan R13. The `initialItems`
 * parameter is retained here for non-browser callers (CLI / tests)
 * that can tolerate snapshot-only catch-up.
 */
/**
 * Create a session bound to a registered agent via POST /v1/sessions.
 *
 * `options` covers the sub-agent / "Add agent" path: a child session is
 * created by passing `parentSessionId` (and optionally a `title`). Leave
 * `subAgentName` unset (or null) for a user-added agent so the runner
 * resolves the child's own bound agent_id rather than walking the
 * parent's declared sub-agent tree. It also covers a session started on a
 * connected host: `hostId` + `workspace` make the server launch its runner
 * there, with the labels and launch settings the new-session page sends.
 * `sandbox` instead asks the server to provision a sandbox for it.
 * Optional fields are only sent when provided, so a plain
 * `createSession(agentId)` posts the same minimal body as before.
 *
 * @param agentId - Durable id of the agent to bind, e.g. "ag_abc123".
 * @param initialItems - Optional history seed (e.g. a first user message).
 * @param options.parentSessionId - Parent session id to attach this
 *   session under as a child, e.g. "conv_parent987".
 * @param options.subAgentName - Sub-agent name for parent-spec-tree
 *   resolution; null/omitted for user-added agents.
 * @param options.title - The session's title, e.g. "Create workflow: Triage flaky
 *   tests", or a child's, e.g. "ui:claude-native-ui:1".
 * @param options.hostId - Connected host to run on, e.g. "host_1".
 * @param options.workspace - Absolute directory on that host.
 * @param options.projectId - File the session in this project, keeping the chosen placement.
 * @param options.sandbox - Run in a new sandbox instead: the provider (null
 *   for the server's first), an optional profile, the repository workspaces
 *   to clone (empty for an empty workspace), and the new host's id when the
 *   server asks the client to choose it.
 * @param options.initialInput - The first message, for a sandbox create; the
 *   server delivers it once the sandbox is up.
 * @param options.labels - Session labels, e.g. a native agent's wrapper labels.
 * @param options.terminalLaunchArgs - Native CLI flags, e.g. a permission mode.
 * @param options.modelOverride - Model to pin, e.g. "claude-opus-4-7".
 * @param options.reasoningEffort - Effort to pin, e.g. "high".
 */
export async function createSession(
  agentId: string,
  initialItems: SessionEventInput[] = [],
  options: {
    parentSessionId?: string;
    subAgentName?: string | null;
    title?: string;
    projectId?: string;
    workflowId?: string;
    hostId?: string;
    workspace?: string;
    sandbox?: {
      provider: string | null;
      profileId?: string;
      profileRevision?: string;
      workspaces: string[];
      hostId?: string;
    };
    initialInput?: SessionEventInput;
    labels?: Record<string, string>;
    terminalLaunchArgs?: string[];
    modelOverride?: string;
    reasoningEffort?: string;
  } = {},
): Promise<Session> {
  const body: {
    agent_id: string;
    initial_items: SessionEventInput[];
    parent_session_id?: string;
    sub_agent_name?: string | null;
    title?: string;
    project_id?: string;
    workflow_id?: string;
    host_id?: string;
    workspace?: string | null;
    git?: null;
    host_type?: "managed";
    sandbox_provider?: string;
    sandbox_profile_id?: string;
    sandbox_profile_revision?: string;
    workspaces?: string[];
    initial_input?: SessionEventInput;
    labels?: Record<string, string>;
    terminal_launch_args?: string[];
    model_override?: string;
    reasoning_effort?: string;
  } = { agent_id: agentId, initial_items: initialItems };
  if (options.workflowId !== undefined) body.workflow_id = options.workflowId;
  if (options.projectId !== undefined) {
    body.project_id = options.projectId;
    // Project launch hints must not replace the dialog's chosen placement.
    body.workspace = options.workspace ?? null;
    body.git = null;
  }
  const { sandbox } = options;
  if (sandbox !== undefined) {
    body.host_type = "managed";
    if (sandbox.provider !== null) body.sandbox_provider = sandbox.provider;
    if (sandbox.profileId !== undefined) {
      body.sandbox_profile_id = sandbox.profileId;
      body.sandbox_profile_revision = sandbox.profileRevision;
    }
    body.workspaces = sandbox.workspaces;
    if (sandbox.hostId !== undefined) body.host_id = sandbox.hostId;
  }
  if (options.initialInput !== undefined) body.initial_input = options.initialInput;
  if (options.parentSessionId !== undefined) {
    body.parent_session_id = options.parentSessionId;
  }
  if (options.subAgentName !== undefined) {
    body.sub_agent_name = options.subAgentName;
  }
  if (options.title !== undefined) {
    body.title = options.title;
  }
  if (options.hostId !== undefined) body.host_id = options.hostId;
  if (options.workspace !== undefined) body.workspace = options.workspace;
  if (options.labels !== undefined) body.labels = options.labels;
  if (options.terminalLaunchArgs !== undefined) {
    body.terminal_launch_args = options.terminalLaunchArgs;
  }
  if (options.modelOverride !== undefined) body.model_override = options.modelOverride;
  if (options.reasoningEffort !== undefined) body.reasoning_effort = options.reasoningEffort;
  const res = await authenticatedFetch("/v1/sessions", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Omnigent-Client": getClientSurface(),
      ...backgroundSessionTitlesRequestHeaders(),
      ...timezoneRequestHeaders(),
    },
    body: JSON.stringify(body),
  });
  return sessionFromWire(await readJsonOrThrow<SessionResponseWire>(res));
}

/** Local coding harnesses whose transcripts can be imported. */
export type ImportSource = "claude" | "codex" | "kimi" | "kiro" | "opencode" | "pi" | "qwen";

/** A specific harness, or "all" to import from every supported harness at once. */
export type ImportSourceSelector = ImportSource | "all";

/** One freshly imported session, for linking to it in the UI. */
export interface ImportedSessionRef {
  id: string;
  /** null when the session had no native title and nothing to synthesize from. */
  title: string | null;
}

/** One session that could not be imported, with a user-facing reason. */
export interface ImportFailureRef {
  /** null when the failing session's id wasn't known (host reported a count only). */
  externalSessionId: string | null;
  source: string | null;
  reason: string;
  /** Stable import code (e.g. ``session_too_large``); null from a server that predates codes. */
  code: string | null;
  /** Whether re-running the import can succeed without the user changing anything. */
  retryable: boolean;
  /** Server log correlation id, when the server reported one. */
  errorId: string | null;
}

/**
 * A failure of the import as a whole — a stream `error` event, a pre-stream
 * HTTP error, or the response body breaking before its terminal `done`
 * (client-side ``stream_interrupted``).
 */
export interface ImportErrorInfo {
  /** Stable import code; null when an older server sent none. */
  code: string | null;
  message: string;
  retryable: boolean;
  errorId: string | null;
  /** Shell commands that fix the problem (e.g. rebuilding Python with SQLite). */
  fixCommands: ImportFixCommand[];
  hostName: string | null;
}

/** One way to fix an import failure: when it applies, and what to paste into a shell. */
export interface ImportFixCommand {
  /** e.g. "macOS"; null from a server that sent bare strings. */
  label: string | null;
  /** Exactly what the copy button copies. */
  command: string;
}

/** One `progress` event: sessions processed so far, out of `total` when known. */
export interface ImportProgress {
  done: number;
  total: number | null;
}

/** Result of a batch local import (`POST /v1/imports/local[/stream]`). */
export interface LocalImportResult {
  imported: number;
  alreadyImported: number;
  failed: number;
  sessions: ImportedSessionRef[];
  /** One entry per failed session, with a reason; length equals `failed`. */
  failures: ImportFailureRef[];
  /**
   * Sessions not imported because there was nothing to import (code
   * `session_empty`: no history). Not failures: nothing was lost.
   */
  skipped: number;
  /** One entry per skipped session; length equals `skipped`. */
  skippedSessions: ImportFailureRef[];
  /** How many sessions the host found; null when it didn't say. */
  total: number | null;
  /** False when the import stopped early (`error` set) — the tally is partial. */
  complete: boolean;
  /** Why the import stopped early; null when it ran to completion. */
  error: ImportErrorInfo | null;
}

/** Client-side code for a response body that broke before its `done` event. */
export const STREAM_INTERRUPTED_IMPORT_CODE = "stream_interrupted";

// Retry semantics per import code (mirrors omnigent/session_import/errors.py).
// A code missing here is a newer peer's: treat it as retryable, since offering
// a retry that fails again costs less than hiding one that would have worked.
const IMPORT_CODE_RETRYABLE: Readonly<Record<string, boolean>> = {
  session_too_large: false,
  already_imported: false,
  // A half-written import is still there on a re-run; only --force replaces it.
  import_incomplete: false,
  host_python_missing_sqlite: false,
  host_offline: true,
  host_unreachable: true,
  host_disconnected: true,
  host_unresponsive: true,
  host_not_connected: false,
  session_unreadable: false,
  session_empty: false,
  session_save_timeout: true,
  session_save_denied: false,
  host_read_failed: false,
  encryption_unavailable: true,
  time_limit_reached: true,
  stream_interrupted: true,
  invalid_request: false,
  internal: true,
};

// Codes for sessions that weren't imported because there was nothing to import.
const SKIPPED_IMPORT_CODES: ReadonlySet<string> = new Set(["session_empty"]);

/**
 * Move skip-coded entries out of `failures` into `skippedSessions`, for a
 * server that reports an empty session as a failure, and fix both counts.
 */
function separateSkipped(
  failed: number,
  failures: ImportFailureRef[],
  skipped: number,
  skippedSessions: ImportFailureRef[],
): Pick<LocalImportResult, "failed" | "failures" | "skipped" | "skippedSessions"> {
  const moved = failures.filter((f) => f.code !== null && SKIPPED_IMPORT_CODES.has(f.code));
  if (moved.length === 0) return { failed, failures, skipped, skippedSessions };
  return {
    failed: Math.max(0, failed - moved.length),
    failures: failures.filter((f) => !moved.includes(f)),
    skipped: skipped + moved.length,
    skippedSessions: [...skippedSessions, ...moved],
  };
}

/** Whether an import that failed with `code` can succeed when simply re-run. */
export function importCodeIsRetryable(code: string | null): boolean {
  return code === null ? true : (IMPORT_CODE_RETRYABLE[code] ?? true);
}

function stringOrNull(value: unknown): string | null {
  return typeof value === "string" && value ? value : null;
}

/** `fix_commands` entries: `{label, command}` objects, or bare strings from older servers. */
function fixCommandsFrom(value: unknown): ImportFixCommand[] {
  if (!Array.isArray(value)) return [];
  const fixes: ImportFixCommand[] = [];
  for (const entry of value) {
    if (typeof entry === "string") {
      if (entry.trim().length > 0) fixes.push({ label: null, command: entry });
    } else if (entry !== null && typeof entry === "object") {
      const { label, command } = entry as Record<string, unknown>;
      if (typeof command === "string" && command.trim().length > 0) {
        fixes.push({ label: stringOrNull(label), command });
      }
    }
  }
  return fixes;
}

// A message may end "… Error ID: err_0123abcd."; the id is shown under Details
// instead of inline.
const INLINE_ERROR_ID_RE = /\s*Error ID: (err_[0-9a-f]+)\.?$/;

/** Split a trailing inline error id off `text`, keeping `errorId` when one was sent. */
function splitInlineErrorId(
  text: string,
  errorId: string | null,
): { text: string; errorId: string | null } {
  const match = INLINE_ERROR_ID_RE.exec(text);
  if (match === null || (errorId !== null && match[1] !== errorId)) return { text, errorId };
  return { text: text.slice(0, match.index), errorId: match[1] };
}

/** Map one `failed`/`failures[]` wire record to an {@link ImportFailureRef}. */
function toImportFailureRef(evt: Record<string, unknown>): ImportFailureRef {
  const code = stringOrNull(evt.code);
  const { text: reason, errorId } = splitInlineErrorId(
    typeof evt.reason === "string" ? evt.reason : "This session could not be imported.",
    stringOrNull(evt.error_id),
  );
  return {
    externalSessionId: typeof evt.external_session_id === "string" ? evt.external_session_id : null,
    source: typeof evt.source === "string" ? evt.source : null,
    reason,
    code,
    retryable: typeof evt.retryable === "boolean" ? evt.retryable : importCodeIsRetryable(code),
    errorId,
  };
}

/** Map a stream `error` event to an {@link ImportErrorInfo}. */
function importErrorFromEvent(evt: Record<string, unknown>): ImportErrorInfo {
  const code = stringOrNull(evt.code);
  const { text: message, errorId } = splitInlineErrorId(
    stringOrNull(evt.message) ?? "Import failed. Try again.",
    stringOrNull(evt.error_id),
  );
  return {
    code,
    message,
    retryable: typeof evt.retryable === "boolean" ? evt.retryable : importCodeIsRetryable(code),
    errorId,
    fixCommands: fixCommandsFrom(evt.fix_commands),
    hostName: stringOrNull(evt.host_name),
  };
}

/** The client-side error for a response body that ended before `done`. */
function streamInterruptedError(processed: number): ImportErrorInfo {
  const unit = processed === 1 ? "session" : "sessions";
  return {
    code: STREAM_INTERRUPTED_IMPORT_CODE,
    message:
      processed > 0
        ? `The connection to Omnigent dropped after ${processed} ${unit}. Import again to continue — sessions already imported are skipped.`
        : "The connection to Omnigent dropped before any sessions were imported. Import again — sessions already imported are skipped.",
    retryable: true,
    errorId: null,
    fixCommands: [],
    hostName: null,
  };
}

// HTTP statuses whose request can succeed as-is when re-sent, for an error from
// a server that predates `import_code`/`retryable` (409 was its "host is offline").
const LEGACY_RETRYABLE_STATUSES = new Set([408, 409, 429]);

/** The friendly text for a host whose tunnel is on another replica. */
function wrongReplicaMessage(hostName: string | null): string {
  const whose = hostName !== null ? `“${hostName}”'s` : "your machine's";
  return `Couldn't reach ${whose} connection. Try again in a few seconds.`;
}

/**
 * Describe whatever {@link importLocalSessions} threw (a pre-stream HTTP
 * {@link ApiError}, or an unexpected error) as an {@link ImportErrorInfo}, so
 * callers render every import failure the same way. `hostName` names the
 * machine for errors from servers that don't.
 */
export function importErrorFromException(
  e: unknown,
  options: { hostName?: string | null } = {},
): ImportErrorInfo {
  if (e instanceof ApiError) {
    const hostName = stringOrNull(e.errorFields.host_name) ?? options.hostName ?? null;
    // A wrong_replica that survived the keyed/keyless re-address: the tunnel is
    // moving between replicas. Older servers send only "host is on another replica".
    if (e.code === WRONG_REPLICA_CODE && e.importCode === null) {
      return {
        code: "host_unreachable",
        message: wrongReplicaMessage(hostName),
        retryable: true,
        errorId: null,
        fixCommands: [],
        hostName,
      };
    }
    const code = e.importCode ?? (e.status === 422 ? "invalid_request" : null);
    const retryable =
      e.retryable ??
      (code !== null
        ? importCodeIsRetryable(code)
        : e.status >= 500 || LEGACY_RETRYABLE_STATUSES.has(e.status));
    const { text: message, errorId } = splitInlineErrorId(
      e.message,
      stringOrNull(e.errorFields.error_id),
    );
    return {
      code,
      message,
      retryable,
      errorId,
      fixCommands: fixCommandsFrom(e.errorFields.fix_commands),
      hostName,
    };
  }
  return {
    code: null,
    message: e instanceof Error && e.message ? e.message : "Import failed. Try again.",
    retryable: true,
    errorId: null,
    fixCommands: [],
    hostName: null,
  };
}

/**
 * Import local transcripts from a chosen host. The
 * host reads + normalizes its own transcripts over the tunnel (they live on
 * that machine, not the server); already-imported sessions are skipped.
 * Passing `sessionId` loads that exact session from `source` without listing
 * local history. Otherwise, `source` may be "all" for every harness at once.
 *
 * Prefers the streaming endpoint `POST /v1/imports/local/stream` (NDJSON):
 * `onSession` fires for each newly imported session as its frame lands, so
 * callers list sessions live instead of waiting out the whole batch, and
 * `options.onProgress` fires per `progress` event ("7 of 20"). A failure after
 * the stream started does NOT throw: the result keeps every session and failure
 * received so far and carries the reason in `error` (`complete: false`) — the
 * server's `error` event, or ``stream_interrupted`` when the body broke before
 * its `done` event (network drop, proxy cut, truncated NDJSON). A by-ID import
 * whose one session arrived is complete even without `done`. Pre-stream HTTP
 * errors throw an {@link ApiError} (see {@link importErrorFromException}).
 * Against a server too old to have the streaming endpoint (404), it falls back
 * to the buffered `POST /v1/imports/local`, which returns the whole tally at
 * once (`onSession` then fires for every session together).
 */
export async function importLocalSessions(
  hostId: string,
  source: ImportSourceSelector,
  limit: number,
  onSession?: (session: ImportedSessionRef) => void,
  sessionId?: string,
  options: { onProgress?: (progress: ImportProgress) => void } = {},
): Promise<LocalImportResult> {
  const body = { host_id: hostId, source, limit, session_id: sessionId };
  let res: Response;
  try {
    res = await authenticatedFetch("/v1/imports/local/stream", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Omnigent-Client": getClientSurface(),
        ...browserAgentToolsRequestHeaders(),
      },
      body: JSON.stringify(body),
    });
  } catch (e) {
    // fetch rejects with a TypeError ("Failed to fetch" / "network error")
    // when the request never got a response — report it like any other drop
    // instead of showing the raw browser text.
    if (!(e instanceof TypeError)) throw e;
    return {
      imported: 0,
      alreadyImported: 0,
      failed: 0,
      sessions: [],
      failures: [],
      skipped: 0,
      skippedSessions: [],
      total: null,
      complete: false,
      error: streamInterruptedError(0),
    };
  }
  // Older server without the streaming endpoint: fall back to the buffered
  // import so a newer client still works against it.
  if (res.status === 404) {
    if (sessionId !== undefined) {
      throw new Error("Direct session import is not supported by this server.");
    }
    return importLocalSessionsBuffered(hostId, source, limit, onSession);
  }
  if (!res.ok) throw await apiErrorFromResponse(res);
  if (res.body === null) throw new Error("Import failed: no response stream.");

  const sessions: ImportedSessionRef[] = [];
  const failures: ImportFailureRef[] = [];
  const skippedEvents: ImportFailureRef[] = [];
  // Assigned from the line handler; an object so the reads after the loop
  // aren't narrowed to their initial nulls.
  const stream: {
    done: Record<string, unknown> | null;
    // `done.failures` / `done.skipped_sessions` back up the streamed `failed` /
    // `skipped` events for a server that sends only the terminal lists.
    doneFailures: ImportFailureRef[];
    doneSkipped: ImportFailureRef[];
    error: ImportErrorInfo | null;
    progress: ImportProgress | null;
  } = { done: null, doneFailures: [], doneSkipped: [], error: null, progress: null };

  const failureRefs = (value: unknown): ImportFailureRef[] =>
    Array.isArray(value)
      ? value
          .filter((f): f is Record<string, unknown> => f !== null && typeof f === "object")
          .map(toImportFailureRef)
      : [];

  const handleLine = (line: string): void => {
    let evt: Record<string, unknown>;
    try {
      evt = JSON.parse(line) as Record<string, unknown>;
    } catch {
      return;
    }
    if (evt.event === "session") {
      const id = typeof evt.session_id === "string" ? evt.session_id : "";
      if (!id) return;
      const ref: ImportedSessionRef = {
        id,
        title: typeof evt.title === "string" ? evt.title : null,
      };
      sessions.push(ref);
      onSession?.(ref);
    } else if (evt.event === "progress") {
      if (typeof evt.done !== "number") return;
      const progress = { done: evt.done, total: typeof evt.total === "number" ? evt.total : null };
      stream.progress = progress;
      options.onProgress?.(progress);
    } else if (evt.event === "failed") {
      failures.push(toImportFailureRef(evt));
    } else if (evt.event === "skipped") {
      skippedEvents.push(toImportFailureRef(evt));
    } else if (evt.event === "done") {
      stream.done = evt;
      stream.doneFailures = failureRefs(evt.failures);
      stream.doneSkipped = failureRefs(evt.skipped_sessions);
    } else if (evt.event === "error") {
      stream.error = importErrorFromEvent(evt);
    }
  };

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buf = "";
  try {
    for (;;) {
      let chunk: ReadableStreamReadResult<Uint8Array>;
      try {
        // Sequential by design: each read waits for the next NDJSON chunk.
        // eslint-disable-next-line no-await-in-loop
        chunk = await reader.read();
      } catch {
        // The body broke mid-read (network drop, proxy cut, tab sleep). What
        // arrived is kept below; a missing `done` then reads as `stream_interrupted`.
        break;
      }
      if (chunk.done) break;
      buf += decoder.decode(chunk.value, { stream: true });
      let idx = buf.indexOf("\n");
      while (idx !== -1) {
        const line = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        if (line) handleLine(line);
        idx = buf.indexOf("\n");
      }
    }
    // A last line without its newline is parsed too: a complete object survives a
    // read error, and a line cut mid-JSON fails to parse and is dropped.
    const tail = (buf + decoder.decode()).trim();
    if (tail) handleLine(tail);
  } finally {
    reader.cancel().catch(() => {});
  }

  const { done, progress } = stream;
  const listedFailures = failures.length > 0 ? failures : stream.doneFailures;
  const listedSkipped = skippedEvents.length > 0 ? skippedEvents : stream.doneSkipped;
  // The server always ends with `done` (even after `error`), so a body without
  // it was cut off. A server `error` that arrived first is the better reason.
  // A by-ID import that delivered its one session did finish, even without `done`.
  const byIdFinished = sessionId !== undefined && sessions.length === 1;
  const error =
    stream.error ??
    (done === null && !byIdFinished
      ? streamInterruptedError(
          Math.max(
            progress?.done ?? 0,
            sessions.length + listedFailures.length + listedSkipped.length,
          ),
        )
      : null);
  const num = (value: unknown, fallback: number): number =>
    typeof value === "number" ? value : fallback;
  return {
    imported: num(done?.imported, sessions.length),
    alreadyImported: num(done?.already_imported, 0),
    ...separateSkipped(
      num(done?.failed, listedFailures.length),
      listedFailures,
      num(done?.skipped, listedSkipped.length),
      listedSkipped,
    ),
    sessions,
    total: typeof done?.total === "number" ? done.total : (progress?.total ?? null),
    // An older server's `done` has no `complete`; then only an error marks it partial.
    complete: error === null && (typeof done?.complete === "boolean" ? done.complete : true),
    error,
  };
}

/**
 * Buffered local import via `POST /v1/imports/local` — the pre-streaming shape,
 * kept as the fallback for a server without the streaming endpoint. Delivers
 * every imported session through `onSession` at once (no live list) so callers
 * behave the same as the streaming path, just without the incremental fill.
 */
async function importLocalSessionsBuffered(
  hostId: string,
  source: ImportSourceSelector,
  limit: number,
  onSession?: (session: ImportedSessionRef) => void,
): Promise<LocalImportResult> {
  const res = await authenticatedFetch("/v1/imports/local", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Omnigent-Client": getClientSurface(),
      ...browserAgentToolsRequestHeaders(),
    },
    body: JSON.stringify({ host_id: hostId, source, limit }),
  });
  const wire = await readJsonOrThrow<{
    imported: number;
    already_imported: number;
    failed: number;
    sessions: { session_id: string; title: string | null }[];
    failures?: Record<string, unknown>[];
    skipped?: number;
    skipped_sessions?: Record<string, unknown>[];
  }>(res);
  const sessions = wire.sessions.map((s) => ({ id: s.session_id, title: s.title }));
  for (const s of sessions) onSession?.(s);
  const skippedSessions = (wire.skipped_sessions ?? []).map(toImportFailureRef);
  return {
    imported: wire.imported,
    alreadyImported: wire.already_imported,
    // Absent from a server predating failure detail (only a count); default to
    // none so the caller can still render the tally.
    ...separateSkipped(
      wire.failed,
      (wire.failures ?? []).map(toImportFailureRef),
      wire.skipped ?? skippedSessions.length,
      skippedSessions,
    ),
    sessions,
    total: null,
    complete: true,
    error: null,
  };
}

/**
 * Create a session with an inline agent bundle via multipart
 * `POST /v1/sessions`.
 *
 * The server creates a session-scoped agent from the uploaded bundle
 * (a `.tar.gz` containing `config.yaml` and optionally `AGENTS.md`)
 * and binds it to the new session in one atomic operation. Session
 * metadata (host, workspace, labels, etc.) is sent as a JSON string
 * in the `metadata` form part.
 *
 * @param bundle - The agent bundle as a `File` (`.tar.gz`).
 * @param metadata - Session-level metadata (host_id, workspace, labels, etc.).
 *   A `project_id` files the session into that project atomically at create
 *   and lets the server default-fill absent fields from the project config.
 * @returns The created session's id, and the id of the session-scoped agent
 *   created from the bundle.
 */
export async function createBundledSession(
  bundle: File,
  metadata: {
    host_id?: string;
    host_type?: string;
    workspace?: string | null;
    workspaces?: string[];
    sandbox_provider?: string;
    sandbox_profile_id?: string;
    sandbox_profile_revision?: string;
    project_id?: string;
    sibling_source_id?: string;
    labels?: Record<string, string>;
    initial_input?: SessionEventInput;
    terminal_launch_args?: string[];
    git?: { branch_name: string; base_branch?: string; existing_worktree?: boolean } | null;
    mcp_registry_services?: string[];
  } = {},
  initialFiles: File[] = [],
): Promise<{ id: string; agentId?: string }> {
  const form = new FormData();
  form.append("metadata", JSON.stringify(metadata));
  form.append("bundle", bundle);
  for (const file of initialFiles) form.append("initial_files", file, file.name);
  const res = await authenticatedFetch("/v1/sessions", {
    method: "POST",
    headers: {
      "X-Omnigent-Client": getClientSurface(),
      ...backgroundSessionTitlesRequestHeaders(),
      ...timezoneRequestHeaders(),
    },
    body: form,
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`Failed to create bundled session: ${res.status} ${text}`);
  }
  // The multipart response uses `session_id` (CreatedSessionResponse),
  // while the JSON path uses `id` (SessionResponse). Normalize to `id`
  // so callers don't need to care which path was taken.
  const body = (await res.json()) as {
    session_id: string;
    agent_id?: string;
  };
  return { id: body.session_id, agentId: body.agent_id };
}

/**
 * Fork (clone) a session into a new one via
 * POST /v1/sessions/{source_id}/fork.
 *
 * The server deep-copies the source's transcript and clones its agent
 * into a fresh session owned by the caller (read access on the source is
 * required). Comments and permissions are NOT copied. Unless
 * `options.sandbox` is given, the fork starts `idle` and unbound — the
 * caller binds their own runner via `PATCH /v1/sessions/{id}`.
 * `options.title` is only sent when provided; omitted, the server derives
 * `"Fork of <source title>"`.
 *
 * @param sourceId - Session to fork, e.g. "conv_abc123".
 * @param options.title - Optional title for the new fork.
 * @param options.agentId - Optional agent to switch the fork to
 *   (e.g. fork a Claude-SDK session into Claude Code). Omitted → keep the
 *   source's agent. The server carries model settings (and native
 *   history) across only within the same provider family.
 * @param options.upToResponseId - Optional truncation point, e.g.
 *   "resp_abc". When set, the fork copies history only up to and including
 *   that response ("fork from here"); omitted, the full history is copied.
 * @param options.config - Optional run-config overrides from the fork
 *   dialog's model / effort / permission-mode pickers. Each field is
 *   opt-in: a field left `undefined` inherits the source (model settings
 *   carry within the same provider family), while a sent field overrides
 *   it. The permission-/approval-mode selector rides `terminalLaunchArgs`
 *   (e.g. `["--permission-mode", "auto"]`); `[]` clears the source's launch
 *   args. `codexBypassSandbox: true` (Codex only) arms the dangerous
 *   full-bypass on the fork — sent only on an explicit, banner-gated pick.
 * @param options.sandbox - Present when the fork should run on a
 *   server-provisioned sandbox instead of a host the caller binds. It asks
 *   for the same background launch a `host_type: "managed"` create
 *   schedules, so the call still returns as soon as the fork row exists —
 *   `host_id` / `workspace` stay null until the sandbox registers.
 *   `provider` names one of the server's configured sandbox providers
 *   (`null` takes its first). `workspace` is a `<url>[#<branch>]`
 *   repository the server clones into the sandbox; `null` gives the fork an
 *   empty sandbox. `workspaces` selects several repositories on providers
 *   that support them; `[]` or `null` clears the selection. Send either
 *   `workspace` or `workspaces`; omitting both inherits every source repo.
 *   `hostId` names the new sandbox host, as on a managed create; omitted,
 *   the server mints one.
 */
export async function forkSession(
  sourceId: string,
  options: {
    title?: string;
    agentId?: string;
    upToResponseId?: string;
    config?: {
      modelOverride?: string;
      reasoningEffort?: string | null;
      terminalLaunchArgs?: string[];
      codexBypassSandbox?: boolean;
    };
    sandbox?: {
      provider?: string | null;
      hostId?: string;
      profileId?: string;
      profileRevision?: string;
    } & (
      | { workspace?: string | null; workspaces?: never }
      | { workspace?: never; workspaces?: string[] | null }
    );
    /** Mark the fork as a side chat (hidden from the left sidebar). */
    sideChat?: boolean;
  } = {},
): Promise<Session> {
  const { title, agentId, upToResponseId, config, sandbox, sideChat } = options;
  const body: {
    title?: string;
    agent_id?: string;
    up_to_response_id?: string;
    model_override?: string;
    reasoning_effort?: string | null;
    terminal_launch_args?: string[];
    codex_bypass_sandbox?: boolean;
    host_type?: "managed";
    sandbox_provider?: string;
    sandbox_profile_id?: string;
    sandbox_profile_revision?: string;
    host_id?: string;
    workspace?: string | null;
    workspaces?: string[] | null;
    side_chat?: boolean;
  } = {};
  if (sideChat) {
    body.side_chat = true;
  }
  if (title !== undefined) {
    body.title = title;
  }
  if (agentId !== undefined) {
    body.agent_id = agentId;
  }
  if (upToResponseId !== undefined) {
    body.up_to_response_id = upToResponseId;
  }
  if (config?.modelOverride !== undefined) {
    body.model_override = config.modelOverride;
  }
  if (config?.reasoningEffort !== undefined) {
    body.reasoning_effort = config.reasoningEffort;
  }
  if (config?.terminalLaunchArgs !== undefined) {
    body.terminal_launch_args = config.terminalLaunchArgs;
  }
  // Only send the dangerous bypass opt-in when explicitly true; omitting it
  // otherwise keeps the request minimal and the server default (no bypass).
  if (config?.codexBypassSandbox) {
    body.codex_bypass_sandbox = true;
  }
  if (sandbox !== undefined) {
    body.host_type = "managed";
    // A provider the server didn't name is omitted so it picks its first.
    if (sandbox.provider != null) {
      body.sandbox_provider = sandbox.provider;
    }
    if (sandbox.profileId !== undefined) {
      body.sandbox_profile_id = sandbox.profileId;
      body.sandbox_profile_revision = sandbox.profileRevision;
    }
    // Key presence is the signal here: an explicit null means "empty
    // sandbox", while omitting it inherits the source's repository.
    if (sandbox.workspace !== undefined) {
      body.workspace = sandbox.workspace;
    }
    if (sandbox.workspaces !== undefined) {
      body.workspaces = sandbox.workspaces;
    }
    if (sandbox.hostId !== undefined) {
      body.host_id = sandbox.hostId;
    }
  }
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(sourceId)}/fork`, {
    method: "POST",
    retryRateLimited: true,
    headers: {
      "Content-Type": "application/json",
      "X-Omnigent-Client": getClientSurface(),
      ...browserAgentToolsRequestHeaders(), // this app's advanced browser tools switch
    },
    body: JSON.stringify(body),
  });
  return sessionFromWire(await readJsonOrThrow<SessionResponseWire>(res));
}

/** A user prompt `/rewind` can return to. */
export interface RewindPrompt {
  /** The prompt's item id, e.g. "msg_abc". */
  itemId: string;
  /** Its text, joined from the prompt's text parts. */
  text: string;
  /** Epoch seconds, when the server recorded it. */
  createdAt?: number;
}

/** Message pages `/rewind` reads per request for prompts. */
const REWIND_PROMPT_PAGES = 5;
const REWIND_PROMPT_PAGE_SIZE = 200;

/** A batch of `/rewind` prompts, newest first. */
export interface RewindPromptsPage {
  prompts: RewindPrompt[];
  /** Pass back as `after` to read older prompts; `null` once none remain. */
  olderCursor: string | null;
}

/**
 * List a session's user prompts, newest first, for the `/rewind` picker.
 *
 * Reads message items only (`GET /v1/sessions/{id}/items?type=message`, which
 * servers advertising `session_rewind` support) and skips hidden context
 * messages. Reads at most {@link REWIND_PROMPT_PAGES} pages per call; the
 * returned cursor continues with older ones.
 *
 * @param sessionId - Session to read, e.g. "conv_abc".
 * @param signal - Aborts the requests when the picker closes.
 * @param after - An `olderCursor` from the previous batch; omit for the newest.
 */
export async function fetchRewindPrompts(
  sessionId: string,
  signal?: AbortSignal,
  after: string | null = null,
): Promise<RewindPromptsPage> {
  const prompts: RewindPrompt[] = [];
  let cursor = after;
  // Each page needs the previous page's cursor.
  /* oxlint-disable no-await-in-loop */
  for (let page = 0; page < REWIND_PROMPT_PAGES; page++) {
    const params = new URLSearchParams({
      limit: String(REWIND_PROMPT_PAGE_SIZE),
      order: "desc",
      type: "message",
    });
    if (cursor) params.set("after", cursor);
    const res = await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(sessionId)}/items?${params}`,
      { signal },
    );
    const body = await readJsonOrThrow<SessionItemsResponseWire>(res);
    for (const item of body.data) {
      if (!isMessageItem(item) || item.role !== "user" || item.is_meta) continue;
      const text = item.content
        .flatMap((part) => (part.type === "input_text" ? [part.text] : []))
        .join("\n");
      prompts.push({ itemId: item.id, text, createdAt: item.created_at });
    }
    if (!body.has_more || body.last_id == null) return { prompts, olderCursor: null };
    cursor = body.last_id;
  }
  /* oxlint-enable no-await-in-loop */
  return { prompts, olderCursor: cursor };
}

/** A file the chosen `/rewind` prompt attached, as the rewound session holds it. */
export interface RewindAttachment {
  /** The prompt's content block type. */
  type: "input_file" | "input_image";
  /** The rewound session's copy of the file, e.g. "file_abc"; absent for an inline attachment. */
  fileId?: string;
  /** An image the prompt carried inline, as a `data:image/...` URI, with no stored file. */
  imageUrl?: string;
  /** A document the prompt carried inline, as a base64 `data:` URI, with no stored file. */
  fileData?: string;
  /** The attachment's name, e.g. "diagram.png". */
  filename: string;
}

/**
 * Rewind a Claude session to just before one of its prompts:
 * `POST /v1/sessions/{id}/rewind`.
 *
 * The server forks the history before the prompt onto the same host and
 * runner and links the source to the fork; the caller opens the fork and puts
 * `prompt` back in its composer.
 *
 * @param sessionId - Session to rewind, e.g. "conv_abc".
 * @param itemId - The user prompt to return to, e.g. "msg_abc".
 * @returns The rewound session's id, the prompt's text and its attachments
 *   (empty from servers that return none).
 */
export async function rewindSession(
  sessionId: string,
  itemId: string,
): Promise<{
  sessionId: string;
  prompt: string;
  attachments: RewindAttachment[];
  attachmentsIncomplete: boolean;
}> {
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(sessionId)}/rewind`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ item_id: itemId }),
  });
  const body = await readJsonOrThrow<{
    session_id: string;
    prompt: string;
    attachments_incomplete?: boolean;
    attachments?: {
      type: RewindAttachment["type"];
      file_id?: string | null;
      image_url?: string | null;
      file_data?: string | null;
      filename: string;
    }[];
  }>(res);
  return {
    sessionId: body.session_id,
    prompt: body.prompt,
    attachmentsIncomplete: body.attachments_incomplete === true,
    attachments: (body.attachments ?? []).map((attachment) => ({
      type: attachment.type,
      ...(attachment.file_id ? { fileId: attachment.file_id } : {}),
      ...(attachment.image_url ? { imageUrl: attachment.image_url } : {}),
      ...(attachment.file_data ? { fileData: attachment.file_data } : {}),
      filename: attachment.filename,
    })),
  };
}

/**
 * Fork a generic side chat in the parent's current working directory.
 * Reuse the parent's live runner, relaunching the parent first if it has
 * stopped. In-process sessions use normal server dispatch. Codex uses its
 * native `/side` fork instead.
 *
 * Like native Codex side chats, these share the parent's workspace. A saved
 * branch may belong to a previous host and must not be required to send.
 *
 * @param sourceId - The parent conversation to fork, e.g. "conv_abc123".
 * @param settings - Model and effort picks for the side chat's first turn.
 * @param options.upToResponseId - Copy the parent's transcript only up to and including
 *   this response, e.g. "resp_abc123"; omitted, the whole transcript is copied.
 * @returns The new side-chat session id.
 * @throws Error when the source is disconnected or the fork / runner launch fails.
 */
export async function createSideChat(
  sourceId: string,
  settings?: SideChatModelSettings,
  options: { upToResponseId?: string } = {},
): Promise<{ childSessionId: string }> {
  let source = await getSession(sourceId);
  if (
    source.runnerOnline === false &&
    source.hostId != null &&
    (source.hostOnline !== false || source.hostResumable)
  ) {
    await retrySession(sourceId);
    source = await getSession(sourceId);
  }
  const { runnerId } = source;
  const canUseRunner =
    source.runnerOnline !== false && (runnerId != null || source.runnerOnline === true);
  if (!canUseRunner) {
    throw new Error("This session is disconnected. Reconnect it before starting a side chat.");
  }
  const fork = await forkSession(sourceId, {
    title: "Side chat",
    sideChat: true,
    config: settings,
    upToResponseId: options.upToResponseId,
  });
  if (runnerId) {
    await updateSession(fork.id, { runnerId });
  }
  return { childSessionId: fork.id };
}

/**
 * Bind an existing (unbound) session to a host + working directory and
 * launch its runner: ``POST /v1/hosts/{hostId}/runners``.
 *
 * This is the fork-resume path — the clone already exists; this picks
 * its host/directory at resume time. When ``git`` is set the server
 * creates a worktree off ``workspace`` (the source repo) and binds the
 * runner to it; otherwise it binds ``workspace`` directly.
 *
 * @param hostId - Host the caller owns to launch on, e.g. ``"host_abc"``.
 * @param sessionId - The (unbound) session to bind, e.g. ``"conv_abc"``.
 * @param workspace - Absolute directory on the host. With ``git`` set,
 *   this is the source repository the worktree branches from.
 * @param git - Optional worktree options. ``baseBranch`` omitted → the
 *   host branches from the repo's current HEAD.
 * @returns The bound runner id.
 * @throws Error carrying the server's failure detail (e.g. a duplicate
 *   branch or an offline host) so the picker can surface it inline.
 */
export async function launchRunner(
  hostId: string,
  sessionId: string,
  workspace: string,
  git?: {
    branchName: string;
    baseBranch?: string;
    existingWorktree?: boolean;
    existingBranch?: boolean;
  },
): Promise<{ runnerId: string }> {
  const body: {
    session_id: string;
    workspace: string;
    git?: {
      branch_name: string;
      base_branch?: string;
      existing_worktree?: boolean;
      existing_branch?: boolean;
    };
  } = { session_id: sessionId, workspace };
  if (git !== undefined) {
    // `existing_worktree` binds a pre-existing worktree (no worktree is
    // created; the branch is recorded for the sidebar + delete flow) and
    // `existing_branch` recreates a worktree for a branch that already
    // exists (the deleted-worktree recreate path) — neither carries a
    // base_branch (nothing new is forked).
    body.git = {
      branch_name: git.branchName,
      ...(git.existingWorktree
        ? { existing_worktree: true }
        : git.existingBranch
          ? { existing_branch: true }
          : git.baseBranch !== undefined
            ? { base_branch: git.baseBranch }
            : {}),
    };
  }
  const res = await authenticatedFetch(`/v1/hosts/${encodeURIComponent(hostId)}/runners`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    // hosts.py raises HTTPException → ``{"detail": "..."}``. Surface the
    // server's reason (bad branch, offline host, already-bound) verbatim.
    let detail = `${res.status} ${res.statusText}`;
    try {
      const err = (await res.json()) as { detail?: string };
      if (typeof err.detail === "string" && err.detail) detail = err.detail;
    } catch {
      // Non-JSON body — keep the status-line fallback.
    }
    throw new Error(detail);
  }
  const wire = (await res.json()) as { runner_id: string };
  return { runnerId: wire.runner_id };
}

/**
 * Move an existing session onto a new server-provisioned sandbox:
 * ``POST /v1/sessions/{sessionId}/managed-host``.
 *
 * The sandbox counterpart of {@link launchRunner}, so the session's runner
 * must be released first (`updateSession(id, { runnerId: "" })`). Returns as
 * soon as the launch is scheduled: `hostId` / `workspace` stay null and the
 * sandbox status reads "provisioning" until the sandbox host registers.
 *
 * @param sessionId - The runner-released session to move, e.g. "conv_abc".
 * @param sandbox.provider - One of the server's configured sandbox providers;
 *   `null` takes its first.
 * @param sandbox.workspace - `<url>[#<branch>]` repository cloned into the
 *   sandbox; `null` gives the session an empty sandbox.
 * @param sandbox.hostId - Id for the new sandbox host, as on a managed
 *   create; omitted, the server mints one.
 * @returns The session snapshot once the move is accepted.
 * @throws ApiError carrying the server's reason (e.g. an unconfigured
 *   provider) so the dialog can surface it inline.
 */
export async function launchManagedHost(
  sessionId: string,
  sandbox: {
    provider: string | null;
    workspace: string | null;
    hostId?: string;
    profileId?: string;
    profileRevision?: string;
  },
): Promise<Session> {
  const body: {
    sandbox_provider?: string;
    workspace?: string;
    host_id?: string;
    sandbox_profile_id?: string;
    sandbox_profile_revision?: string;
  } = {};
  if (sandbox.provider !== null) body.sandbox_provider = sandbox.provider;
  if (sandbox.workspace !== null) body.workspace = sandbox.workspace;
  if (sandbox.hostId !== undefined) body.host_id = sandbox.hostId;
  if (sandbox.profileId !== undefined) body.sandbox_profile_id = sandbox.profileId;
  if (sandbox.profileRevision !== undefined) {
    body.sandbox_profile_revision = sandbox.profileRevision;
  }
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/managed-host`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return sessionFromWire(await readJsonOrThrow<SessionResponseWire>(res));
}

/**
 * PATCH mutable session properties.
 *
 * `null` on `reasoningEffort` / `modelOverride` sends the server's
 * ``"default"`` clear alias (matches the REPL's ``/effort | /model
 * default``). `null` on `costControlModeOverride` /
 * `subagentRoutingOverride` is sent as a JSON ``null`` — for those fields
 * "off" is a real value, so explicit null (not an alias) is the server's
 * clear signal. Clearing sub-agent routing lands the session on Default,
 * the same place ``"off"`` does.
 *
 * `silent: true` persists without forwarding a live command into a native
 * harness. Use it only for persistence-only updates, such as detaching a
 * runner while clearing its model override.
 *
 * A change a rate limiter refuses (429) is sent again once the limit allows, like
 * other user writes. A newer change of any of the same settings supersedes one still
 * waiting, which then rejects with a superseded-write error (`isSupersededWrite`).
 */
export async function updateSession(
  sessionId: string,
  updates: {
    reasoningEffort?: string | null;
    modelOverride?: string | null;
    codexPlanMode?: boolean;
    /**
     * Claude-native permission mode to switch a RUNNING session to, e.g.
     * `"auto"`. Rejected by the server unless it's shift+tab-reachable
     * (see `CLAUDE_NATIVE_SWITCHABLE_PERMISSION_MODES`), and the PATCH
     * fails if the live TUI didn't actually land on it — so a resolved
     * promise means the mode really changed.
     */
    claudePermissionMode?: string;
    /**
     * Codex-native approval mode to switch a RUNNING session to, one of
     * `"ask-for-approval"`, `"approve-for-me"`, `"full-access"`, `"read-only"`
     * (Codex's `/permissions` presets; the set is codex-version-dependent).
     * Rejected by the server unless the session is codex-native, and the PATCH
     * fails unless the runner confirms Codex applied it via its `/permissions`
     * popup — so a resolved promise means the mode really changed.
     */
    codexApprovalMode?: string;
    costControlModeOverride?: "on" | "off" | null;
    subagentRoutingOverride?: "on" | "off" | null;
    /**
     * Owner opt-in that lets people with view (read-only) access browse the
     * workspace files. Owner-only server-side. `true`/`false` set or clear it.
     */
    shareWorkspaceFiles?: boolean;
    runnerId?: string;
    silent?: boolean;
    labels?: Record<string, string>;
  },
): Promise<Session> {
  const body: Record<string, string | boolean | null | Record<string, string>> = {};
  if ("reasoningEffort" in updates) {
    body.reasoning_effort = updates.reasoningEffort ?? "default";
  }
  if ("modelOverride" in updates) {
    body.model_override = updates.modelOverride ?? "default";
  }
  if (updates.codexPlanMode !== undefined) {
    body.collaboration_mode = updates.codexPlanMode ? "plan" : "default";
  }
  if (updates.claudePermissionMode !== undefined) {
    body.permission_mode = updates.claudePermissionMode;
  }
  if (updates.codexApprovalMode !== undefined) {
    body.approval_mode = updates.codexApprovalMode;
  }
  if ("costControlModeOverride" in updates) {
    body.cost_control_mode_override = updates.costControlModeOverride ?? null;
  }
  if ("subagentRoutingOverride" in updates) {
    body.subagent_routing_override = updates.subagentRoutingOverride ?? null;
  }
  if (updates.shareWorkspaceFiles !== undefined) {
    body.share_workspace_files = updates.shareWorkspaceFiles;
  }
  if (updates.runnerId !== undefined) {
    body.runner_id = updates.runnerId;
  }
  if (updates.labels !== undefined) {
    // Merge-upsert on the server; an empty-string value clears a label
    // (e.g. the pinned flag on unpin — see PATCH /v1/sessions handler).
    body.labels = updates.labels;
  }
  // A newer change of any of these settings supersedes this one while it waits out a
  // rate limit: its late retry would otherwise land after the newer pick and undo it.
  const replaces = Object.keys(body).map((field) => `session:${sessionId}:setting:${field}`);
  if (updates.silent) {
    body.silent = true;
  }
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(sessionId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    retryRateLimited: true,
    replaces,
  });
  return sessionFromWire(await readJsonOrThrow<SessionResponseWire>(res));
}

interface RunnerSummaryWire {
  runner_id: string;
  online: boolean;
  harnesses?: string[];
}

interface RunnerSummary {
  runnerId: string;
  online: boolean;
  harnesses: string[];
}

function runnerFromWire(wire: RunnerSummaryWire): RunnerSummary {
  return {
    runnerId: wire.runner_id,
    online: wire.online,
    harnesses: wire.harnesses ?? [],
  };
}

/** List currently online runners known to the server. */
export async function listRunners(): Promise<RunnerSummary[]> {
  const res = await authenticatedFetch("/v1/runners");
  const body = await readJsonOrThrow<{ data?: RunnerSummaryWire[] }>(res);
  return (body.data ?? []).map(runnerFromWire);
}

/**
 * Bind a session to the only online runner, if the choice is
 * unambiguous. Returns null when no runner is online.
 */
export async function bindOnlyOnlineRunner(sessionId: string): Promise<Session | null> {
  const runners = (await listRunners()).filter((runner) => runner.online);
  if (runners.length === 0) return null;
  if (runners.length > 1) {
    throw new Error(`Cannot choose runner: ${runners.length} runners are online`);
  }
  return updateSession(sessionId, { runnerId: runners[0]!.runnerId });
}

/**
 * Snapshot a session. Per the reconnect contract
 * (`omnigent/server/API.md` §Reconnect Contract), callers should
 * open the live stream FIRST, then call this, then dedupe items by
 * `id`. Calling this alone returns committed state at that moment
 * with no transient (delta) coverage.
 */
export async function getSession(sessionId: string): Promise<Session> {
  const readMarker = muteReadMarker();
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(sessionId)}`);
  return reconcileMuteLabel(
    sessionFromWire(await readJsonOrThrow<SessionResponseWire>(res)),
    readMarker,
  );
}

export interface SessionRepositoryBranch {
  url: string;
  branch: string | null;
  /** Whether this branch exists on the clone remote; null when it cannot be checked. */
  pushed: boolean | null;
}

export async function fetchSessionRepositoryBranches(
  sessionId: string,
  signal?: AbortSignal,
): Promise<{ repositories: SessionRepositoryBranch[] }> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/resources/repository-branches`,
    { signal },
  );
  return readJsonOrThrow(res);
}

/**
 * Snapshot a session without committed items, liveness, or subtree usage.
 *
 * Use this (not `getSession`) when the caller hydrates the transcript
 * via `fetchSessionItemsPage` and reads liveness from the /health poll +
 * WS stream — i.e. the chat surface's snapshot consumers. Subtree usage
 * is fetched separately with `getSessionUsage`, so a large spawn tree
 * cannot delay opening the conversation. The returned `Session` has
 * `items: []` and `usageIncluded: false`; callers needing a full snapshot
 * use `getSession`. Older servers ignore the params, include usage, and
 * need no separate usage request.
 *
 * NOTE: keep all consumers of a given react-query key (`["session", id]`)
 * on the SAME variant — mixing full and slim under one key would let a
 * cached slim snapshot serve a caller that expected items.
 */
export interface GetSessionSlimOptions {
  /**
   * Ask the AP server to refresh runner-backed session state before
   * returning the snapshot. Used by page-load/bind paths so a browser
   * refresh pierces stale server-side capability caches.
   */
  refreshState?: boolean;
  /** Cancel this request when the owning operation ends or times out. */
  signal?: AbortSignal;
}

export async function getSessionSlim(
  sessionId: string,
  options: GetSessionSlimOptions = {},
): Promise<Session> {
  const params = new URLSearchParams({
    include_items: "false",
    include_liveness: "false",
    include_usage: "false",
  });
  if (options.refreshState === true) params.set("refresh_state", "true");
  const readMarker = muteReadMarker();
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}?${params.toString()}`,
    { signal: options.signal },
  );
  return reconcileMuteLabel(
    sessionFromWire(await readJsonOrThrow<SessionResponseWire>(res)),
    readMarker,
  );
}

export interface SessionSignInLink {
  pending: boolean;
  url: string | null;
  code: string | null;
}

/**
 * Ask the session's host for the sign-in prompt its terminal shows right now.
 *
 * A link saved in an error card is bound to the launcher process that printed
 * it and goes stale once that process moves on, so the card asks at click time.
 */
export async function getSessionSignInLink(
  sessionId: string,
  options: { signal?: AbortSignal } = {},
): Promise<SessionSignInLink> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/sign-in-link`,
    { signal: options.signal },
  );
  return readJsonOrThrow<SessionSignInLink>(res);
}

export interface SessionUsageSnapshot {
  id: string;
  totalCostUsd: number | null;
  costHidden: boolean;
  usageByModel: Record<string, ModelUsage> | null;
}

/** Read usage outside the shared metadata query; ignore unrelated snapshot fields. */
export async function getSessionUsage(
  sessionId: string,
  options: { signal?: AbortSignal } = {},
): Promise<SessionUsageSnapshot> {
  const params = new URLSearchParams({
    include_usage: "true",
    include_items: "false",
    include_liveness: "false",
    refresh_state: "false",
  });
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}?${params.toString()}`,
    { signal: options.signal },
  );
  const wire =
    await readJsonOrThrow<
      Pick<SessionResponseWire, "id" | "total_cost_usd" | "cost_hidden" | "usage_by_model">
    >(res);
  return {
    id: wire.id,
    totalCostUsd: wire.total_cost_usd ?? null,
    costHidden: wire.cost_hidden === true,
    usageByModel: usageByModelFromWire(wire.usage_by_model),
  };
}

/** How an attachment reaches the model: sent inline, saved to disk, or not delivered. */
export type ContextAttachmentDelivery = "inline" | "workspace" | "missing";

export interface ContextBreakdownAttachment {
  fileId: string | null;
  filename: string | null;
  contentType: string | null;
  bytes: number | null;
  delivery: ContextAttachmentDelivery;
  /** Estimated tokens; null when the type has no reliable estimate or it is not inline. */
  estimatedTokens: number | null;
}

export type ContextCategoryKind =
  "system_prompt" | "skills" | "tools" | "attachments" | "history" | "message" | "other" | "free";

/** Whether a figure is the provider's report, a size-based estimate, or absent. */
export type ContextCategorySource = "measured" | "estimated" | "unknown";

/** One row of the breakdown, resolved by the server. */
export interface ContextBreakdownCategory {
  kind: ContextCategoryKind;
  /** Null when the row has no figure. */
  tokens: number | null;
  source: ContextCategorySource;
  /** Who produced the row: the server from stored content, or the runner from its request. */
  origin: "runner" | "server";
  /** Items the row covers, e.g. attachments; null when a count does not apply. */
  count: number | null;
  detail: string | null;
}

/** What fills a session's context window: the measured total and the rows it splits into. */
export interface SessionContextBreakdown {
  /** The provider-reported usage read with this breakdown; null before any report. */
  measured: { totalTokens: number; contextWindow: number | null } | null;
  /** Rows in display order, including the remainder and free space. */
  categories: ContextBreakdownCategory[];
  /** The itemized estimates add up to more than the measured total. */
  estimatesExceedMeasured: boolean;
  attachments: ContextBreakdownAttachment[];
  /** Ratio behind the text estimates, e.g. 4. */
  bytesPerToken: number;
}

interface ContextBreakdownAttachmentWire {
  file_id?: string | null;
  filename?: string | null;
  content_type?: string | null;
  bytes?: number | null;
  delivery: ContextAttachmentDelivery;
  estimated_tokens?: number | null;
}

interface ContextBreakdownCategoryWire {
  kind: ContextCategoryKind;
  tokens?: number | null;
  source: ContextCategorySource;
  origin?: "runner" | "server";
  count?: number | null;
  detail?: string | null;
}

interface SessionContextBreakdownWire {
  measured?: { total_tokens: number; context_window?: number | null } | null;
  categories?: ContextBreakdownCategoryWire[];
  estimates_exceed_measured?: boolean;
  attachments?: ContextBreakdownAttachmentWire[];
  bytes_per_token?: number;
}

/** Fetch what fills a session's context window (system prompt, tools, attachments, history). */
export async function getSessionContextBreakdown(
  sessionId: string,
  options: { signal?: AbortSignal } = {},
): Promise<SessionContextBreakdown> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/context-breakdown`,
    { signal: options.signal },
  );
  const wire = await readJsonOrThrow<SessionContextBreakdownWire>(res);
  return {
    measured: wire.measured
      ? {
          totalTokens: wire.measured.total_tokens,
          contextWindow: wire.measured.context_window ?? null,
        }
      : null,
    categories: (wire.categories ?? []).map((category) => ({
      kind: category.kind,
      tokens: category.tokens ?? null,
      source: category.source,
      origin: category.origin ?? "server",
      count: category.count ?? null,
      detail: category.detail ?? null,
    })),
    estimatesExceedMeasured: wire.estimates_exceed_measured ?? false,
    attachments: (wire.attachments ?? []).map((attachment) => ({
      fileId: attachment.file_id ?? null,
      filename: attachment.filename ?? null,
      contentType: attachment.content_type ?? null,
      bytes: attachment.bytes ?? null,
      delivery: attachment.delivery,
      estimatedTokens: attachment.estimated_tokens ?? null,
    })),
    bytesPerToken: wire.bytes_per_token ?? 4,
  };
}

/** One page of a session's committed items, in chronological order. */
export interface SessionItemsPage {
  /** Items oldest-to-newest, ready to feed `itemsToBlocks`. */
  items: ConversationItem[];
  /** True when older items exist before the first item in this page. */
  hasMore: boolean;
}

/**
 * Fetch one page of a session's committed items, oldest-to-newest.
 *
 * Opening a conversation hydrates only the most recent page; scroll-up
 * loading passes the oldest loaded item id as `olderThan` to page
 * backwards. This bounds how many items are fetched, parsed, and
 * rendered up front, so opening a long transcript stays fast — full
 * history stays reachable by paging older.
 *
 * The server orders by position, so we request the newest `limit` items
 * (`order=desc`, plus `after` the cursor when paging back) and reverse
 * to chronological. `has_more` reports whether still-older items remain.
 */
export async function fetchSessionItemsPage(
  sessionId: string,
  {
    olderThan,
    limit = SESSION_HISTORY_PAGE_SIZE,
    signal,
    previewToolOutput = false,
  }: { olderThan?: string; limit?: number; signal?: AbortSignal; previewToolOutput?: boolean } = {},
): Promise<SessionItemsPage> {
  const params = new URLSearchParams({ limit: String(limit), order: "desc" });
  // "Older than the cursor" within a descending scan = items after it.
  if (olderThan) params.set("after", olderThan);
  if (previewToolOutput) params.set("tool_output", "preview");
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/items?${params}`,
    { signal },
  );
  const page = await readJsonOrThrow<SessionItemsResponseWire>(res);
  // Server returns newest-first; reverse to chronological for rendering.
  const items = [...page.data].reverse();
  return {
    items: previewToolOutput ? await withFullCardOutputs(sessionId, items, signal) : items,
    hasMore: page.has_more,
  };
}

const FULL_OUTPUT_TOOLS: ReadonlySet<string> = new Set([
  "AskUserQuestion",
  "ExitPlanMode",
  "sys_advise_models",
  "sys_session_create",
  "sys_session_message",
  ...MARKED_JOURNAL_WRITES,
]);

async function withFullCardOutputs(
  sessionId: string,
  items: ConversationItem[],
  signal?: AbortSignal,
): Promise<ConversationItem[]> {
  const toolNameByCallId = new Map<string, string>();
  for (const item of items) {
    if (isFunctionCallItem(item)) toolNameByCallId.set(item.call_id, item.name);
  }
  const needsFull = (item: ConversationItem): boolean => {
    if (!isFunctionCallOutputItem(item) || !item.output_truncated) return false;
    const name = toolNameByCallId.get(item.call_id);
    if (name === undefined) return true;
    const { server, tool } = splitToolName(name);
    if (server !== undefined) return false;
    return (
      FULL_OUTPUT_TOOLS.has(tool) ||
      (FILE_EDIT_TOOL_NAMES.includes(tool) && /^\s*[[{]/.test(item.output))
    );
  };
  const results = await Promise.allSettled(
    items.filter(needsFull).map((item) => fetchSessionItem(sessionId, item.id, signal)),
  );
  signal?.throwIfAborted();
  const full = new Map(
    results.flatMap((result) =>
      result.status === "fulfilled" ? [[result.value.id, result.value] as const] : [],
    ),
  );
  return items.map((item) => full.get(item.id) ?? item);
}

export async function fetchSessionItem(
  sessionId: string,
  itemId: string,
  signal?: AbortSignal,
): Promise<FunctionCallOutputItem> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/items/${encodeURIComponent(itemId)}`,
    { signal },
  );
  return readJsonOrThrow<FunctionCallOutputItem>(res);
}

/**
 * Build a portable JSONL export of a session's transcript.
 *
 * Same format as `omnigent session export` (see `session_export` in
 * `omnigent/cli.py`): the first line is the session metadata
 * (`record_type: "session_meta"`), every following line is one committed
 * item (`record_type: "item"`) in chronological order, so the file
 * round-trips through `omnigent session import`. Records keep the raw
 * wire shape rather than the SPA's parsed types for that parity.
 */
export async function exportSessionTranscript(sessionId: string): Promise<string> {
  const metaParams = new URLSearchParams({
    include_items: "false",
    include_liveness: "false",
  });
  const metaRes = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}?${metaParams}`,
  );
  const meta = await readJsonOrThrow<Record<string, unknown>>(metaRes);
  const lines = [JSON.stringify({ record_type: "session_meta", ...meta })];

  // Pages are a cursor chain (each request needs the previous last_id),
  // so the fetches cannot run in parallel.
  /* oxlint-disable no-await-in-loop */
  let after: string | null = null;
  for (;;) {
    const params = new URLSearchParams({ limit: "500", order: "asc" });
    if (after) params.set("after", after);
    const res = await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(sessionId)}/items?${params}`,
    );
    const page = await readJsonOrThrow<{
      data: Record<string, unknown>[];
      has_more?: boolean;
      last_id?: string | null;
    }>(res);
    for (const item of page.data) {
      lines.push(JSON.stringify({ record_type: "item", ...item }));
    }
    if (!page.has_more || page.last_id == null) break;
    after = page.last_id;
  }
  /* oxlint-enable no-await-in-loop */
  return lines.join("\n") + "\n";
}

/**
 * Items the initial window requests, in one round trip.
 *
 * Opening a session must not keep fetching afterwards: growing the window
 * from the transcript's layout effect meant the reader watched history land
 * for seconds after the page had already settled, with the content shifting
 * under them each time — and they never asked for it. So the open pays for a
 * single, larger page instead, and older history is fetched only when they
 * actually scroll up.
 *
 * Sized to cover the previous prompt for a normal turn without the walk this
 * replaces; a tool-heavy turn can still run longer, and reaching further back
 * is then the reader's scroll, not a background fetch.
 */
export const INITIAL_WINDOW_ITEMS = 100;

/**
 * Items per scroll-up page (`loadMoreHistory`): the same as opening a session.
 * Pages are sequential round trips, and a tool-heavy turn folds hundreds of
 * items into one row, so small pages leave the reader waiting at the top.
 * Past this size, a full scroll-back gets only a little faster, while each
 * page's download and wait keep growing.
 */
export const OLDER_HISTORY_PAGE_ITEMS = 100;

/**
 * Flatten a `GET /v1/sessions/{id}` item into the flat
 * `ConversationItem` shape used by `itemsToBlocks`.
 *
 * The sessions snapshot serializes items as
 * `{id, type, status, response_id, created_at, data: {...}}` (Pydantic
 * model), while `GET /v1/conversations/{id}/items` flattens via
 * `to_api_dict()` to `{id, type, status, response_id, ...fields}`.
 * `itemsToBlocks` expects the flat shape. Spread `data` up to the top
 * level on flat items; pass through items that already look flat.
 *
 * Follow-up: align the server to use `to_api_dict()` in the session
 * snapshot route — once that lands, this helper is dead code.
 */
export function flattenSessionItem(item: SessionItem): ConversationItem {
  if (!isNestedSessionItem(item)) return item;
  const { data, ...rest } = item;
  return { ...rest, ...data } as ConversationItem;
}

function isNestedSessionItem(item: SessionItem): item is NestedSessionItem {
  return "data" in item && typeof (item as NestedSessionItem).data === "object";
}

/** The server's ErrorCode.HOST_OFFLINE: a held send whose host is offline. */
export const HOST_OFFLINE_CODE = "host_offline";
/** The server's ErrorCode.SANDBOX_STARTING: a held send that waited out its sandbox's launch. */
export const SANDBOX_STARTING_CODE = "sandbox_starting";
/** A request answered by a sign-in page instead of the API. */
export const SIGN_IN_EXPIRED_CODE = "sign_in_expired";

/**
 * Tells the server this client keeps a refused send (host offline, sandbox starting) and
 * resends it.
 */
const HOST_OFFLINE_HOLD_HEADER = "x-omnigent-hold-when-host-offline";

/**
 * Submit a single event to a session. Validated server-side per the
 * `type` discriminator (`message`, `function_call_output`,
 * `interrupt`, `approval`, etc.); item-typed events are persisted
 * synchronously before the route returns, then `session.input.consumed`
 * fires on the live stream.
 */
export async function postEvent(
  sessionId: string,
  event: SessionEventInput,
  opts?: {
    holdWhenHostOffline?: boolean;
    /** Off where the caller resends a rate-limited event itself. */
    retryRateLimited?: boolean;
    /** Stops the request, including a rate-limit resend still waiting. */
    signal?: AbortSignal;
  },
): Promise<PostEventResponse> {
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(sessionId)}/events`, {
    method: "POST",
    retryRateLimited: opts?.retryRateLimited,
    signal: opts?.signal,
    headers: {
      "Content-Type": "application/json",
      ...backgroundSessionTitlesRequestHeaders(),
      ...(opts?.holdWhenHostOffline ? { [HOST_OFFLINE_HOLD_HEADER]: "on" } : {}),
    },
    body: JSON.stringify(event),
  });
  // Throw a typed ApiError (not the bare status line) so callers can branch
  // on `code` — e.g. surface a friendly "runner didn't come online" message
  // for the 503 the server returns when a host-bound runner never connects.
  if (!res.ok) throw await apiErrorFromResponse(res);
  const body = (await res.json().catch((error: unknown): never => {
    // An auth layer's login page answers the POST with a 200 HTML page: an expired
    // sign-in, not a malformed reply.
    if ((res.headers.get("content-type") ?? "").toLowerCase().includes("text/html")) {
      throw new ApiError(
        "Your sign-in expired. Reload the page to sign in again.",
        401,
        SIGN_IN_EXPIRED_CODE,
      );
    }
    throw error;
  })) as {
    queued: boolean;
    item_id?: string;
    denied?: boolean;
    pending_id?: string;
    recovered?: boolean;
    recovery?: PostEventResponse["recovery"];
    session_id?: string;
  };
  return postEventResponseFromWire(body);
}

/**
 * Open the session live-tail SSE stream. Returns the raw fetch
 * `Response` so callers can pipe `res.body` through `parseSseStream`
 * (in `./sse`). The caller is responsible for aborting the request
 * via the supplied signal (on `switchTo` / tab unload).
 *
 * Holding this stream open registers the user as a session *viewer*
 * (presence circles). `opts.idle` is the connect-time presence idle
 * flag — the stream URL is the entire presence uplink, so an idle
 * flip mid-view arrives as a reconnect carrying the new value.
 *
 * The fetch itself throws only on network failure; HTTP errors
 * surface as `res.ok === false`. Callers must check `res.ok` before
 * consuming the body.
 */
export function openSessionStream(
  sessionId: string,
  signal: AbortSignal,
  opts?: { idle?: boolean },
): Promise<Response> {
  const query = opts?.idle ? "?idle=true" : "";
  return authenticatedFetch(`/v1/sessions/${encodeURIComponent(sessionId)}/stream${query}`, {
    headers: { Accept: "text/event-stream" },
    signal,
  });
}

/**
 * Send a user-initiated cancel into the session. Co-emits
 * `session.interrupted` (transient) and `response.incomplete` (with
 * `incomplete_details.reason == "user_interrupt"`) on the live
 * stream — clients can mark the bubble interrupted from either.
 * Native side chats include their observed response id to target the exact turn.
 */
export function interrupt(
  sessionId: string,
  responseId?: string,
  opts?: { signal?: AbortSignal },
): Promise<PostEventResponse> {
  return postEvent(
    sessionId,
    { type: "interrupt", data: responseId ? { response_id: responseId } : {} },
    // A main-chat interrupt names no turn: replayed after a rate limit, it could stop a turn
    // the user started meanwhile. Its caller resends it only while that turn lasts.
    { retryRateLimited: false, signal: opts?.signal },
  );
}

/**
 * Move a running Claude Code native task (such as a shell command) to the background, as
 * Ctrl+B does in its terminal. The turn continues while the task keeps running.
 */
export function runInBackground(sessionId: string): Promise<PostEventResponse> {
  return postEvent(sessionId, { type: "run_in_background", data: {} });
}

/**
 * Terminate a live session without deleting its conversation. The
 * transcript stays viewable; only the running process is stopped.
 * Owner-only server-side. For claude-native sessions the bound runner
 * hard-kills the tmux pane the `claude` binary runs in — the analog
 * of exiting from inside tmux, but driven from the web UI.
 */
export function stopSession(sessionId: string): Promise<PostEventResponse> {
  // Names no process: replayed after a rate limit, it could stop one started since.
  return postEvent(sessionId, { type: "stop_session", data: {} }, { retryRateLimited: false });
}

/** Send *text* to a session as a plain user message, e.g. from a page other than its chat. */
export function sendUserMessage(
  sessionId: string,
  text: string,
  workflowRunId?: string,
): Promise<PostEventResponse> {
  return postEvent(sessionId, {
    type: "message",
    data: { role: "user", content: [{ type: "input_text", text }] },
    ...(workflowRunId ? { workflow_run_id: workflowRunId } : {}),
  });
}

/** Reconnect or relaunch the existing runner without replaying user input. */
export function retrySession(sessionId: string): Promise<PostEventResponse> {
  // Replayed after a rate limit, it could restart work the user has moved past.
  return postEvent(sessionId, { type: "retry_session", data: {} }, { retryRateLimited: false });
}

// Multiple error cards can describe the same failed turn.
const failedTurnContinuations = new Map<string, Promise<void>>();

/**
 * Continue a turn whose upstream model call failed mid-stream (rate limit,
 * transient gateway error) without replaying the original prompt or tools —
 * the runner itself is healthy, only the turn died.
 */
export function continueFailedTurn(sessionId: string): Promise<void> {
  const pending = failedTurnContinuations.get(sessionId);
  if (pending) return pending;

  const retry = sendUserMessage(sessionId, "Please continue from where you left off.")
    .then((result) => {
      if (result.denied) throw new Error("The retry was blocked by a policy");
      if (!result.queued) throw new Error("The retry was not accepted");
    })
    .finally(() => {
      failedTurnContinuations.delete(sessionId);
    });
  failedTurnContinuations.set(sessionId, retry);
  return retry;
}

/**
 * Resolve an outstanding elicitation via its dedicated URL endpoint
 * (URL-based elicitation): `POST /v1/sessions/{id}/elicitations/{eid}/resolve`
 * with the MCP-shape `ElicitResult` body. The elicitation id rides in
 * the URL path, not the body.
 *
 * Same effect as the legacy `approval` session event — both converge on
 * the server's `_resolve_elicitation` (harness Future + sidebar clear +
 * runner forward) — but routing the verdict through the resource-scoped
 * URL keeps human approval on a dedicated, owner-gated path rather than
 * an in-band session event. The `ApprovalCard` UX is unchanged; only the
 * submit target moves.
 */
export async function approve(
  sessionId: string,
  elicitationId: string,
  result: ElicitResult,
): Promise<PostEventResponse> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/elicitations/` +
      `${encodeURIComponent(elicitationId)}/resolve`,
    {
      method: "POST",
      retryRateLimited: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(result),
    },
  );
  if (!res.ok) {
    const error = await apiErrorFromResponse(res);
    if (error.status === 409 && error.code === "parent_answer_in_flight") {
      return { queued: false, alreadyAnswered: true };
    }
    throw error;
  }
  return postEventResponseFromWire(
    await readJsonOrThrow<{ queued: boolean; item_id?: string; already_answered?: boolean }>(res),
  );
}
