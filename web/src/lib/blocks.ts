import type { ApprovalSendFailure } from "./approvalSendFailure";
import type { AssistantMessagePhase, TerminalCommandSubmission } from "./conversationItems";
import type { NativePermissionDelivery } from "./nativePermissionDelivery";
// Mirrors sdks/python-client/omnigent_client/_blocks.py.
//
// Hand-ported. When _blocks.py changes, update this file and the
// matching reducer logic in blockStream.ts. See web/README.md
// "Reducer parity" for the workflow.
//
// Naming: Python uses snake_case fields + PascalCase class names; TS
// uses camelCase fields + a `type` discriminator string equal to the
// Python class name lowercased (e.g. ResponseStartBlock → "response_start").

import { capitalizeAgentName } from "./agentLabels";
import { agentRootName } from "./forkHarness";
import { nativeCodingAgentForAgentName } from "./nativeCodingAgents";
import { WORKFLOW_QUESTION_PHASE } from "./sessionJournal";
import type { RoutingDecisionExtras } from "./routingDecision";
import type {
  AgyPermission,
  CodexPersistMode,
  FileEditRequest,
  RememberScope,
  Response,
} from "./types";

/**
 * Metadata attached to every stream block.
 *
 * - `agent`: name of the agent that produced this block, e.g.
 *   `"coder.researcher"`. `null` for the root agent.
 * - `depth`: nesting depth of the agent in the sub-agent tree
 *   (count of `.` in `agent`, or 0 when `agent` is null).
 * - `turn`: turn number within the current response.
 * - `timestamp`: monotonic-ish timestamp (seconds) when the block was created.
 * - `responseId`: server-assigned response id this block belongs to.
 *   Empty string for synthetic blocks not associated with a server
 *   response yet (e.g. an optimistic user-message block before
 *   `response.created` arrives).
 * - `itemId`: server-assigned item id this block originated from. Set
 *   on blocks derived from `response.output_item.done` (tool calls,
 *   native tools, finalized assistant messages) and on every block
 *   produced by `itemsToBlocks` (historical hydration). `null` for
 *   ephemeral blocks (text/reasoning chunks emitted before their item
 *   is finalized, lifecycle markers like `response_start`).
 * - `createdBy`: email of the human author. Omitted for agent/tool/system
 *   items and older history.
 */
export interface BlockContext {
  agent: string | null;
  depth: number;
  turn: number;
  timestamp: number;
  responseId: string;
  itemId: string | null;
  createdBy?: string;
  /** Server-side creation time (unix epoch seconds), when the item came
   *  from history hydration. A DIFFERENT clock from `timestamp` (page-
   *  relative `performance.now()` seconds, live streaming only) — never
   *  mix the two; each is only compared against itself. */
  createdAtS?: number;
  /** Client-side creation time (unix epoch seconds) for LIVE blocks, which
   *  carry no server stamp yet. Display-only (bubble timestamps) — a THIRD
   *  clock that must never feed `turnWorkedForS`/`turnLastActivityAtS`,
   *  whose same-clock guards assume `createdAtS` is server-stamped. */
  clientCreatedAtS?: number;
}

/**
 * An image attached to a user message.
 *
 * Uploads carry a `file_id` addressing stored session bytes. A session
 * imported from another harness carries the bytes inline as an `image_url`
 * data URI instead and has no `file_id` at all, and a truncated transcript can
 * carry neither — so both fields are optional and every reader narrows with
 * {@link imagePreview}.
 */
export interface ImageContentBlock {
  type: "input_image";
  file_id?: string;
  image_url?: string;
  filename?: string;
}

/** Per-message-item content blocks. Both user input and assistant output. */
export type MessageContentBlock =
  | { type: "input_text"; text: string }
  | ImageContentBlock
  | { type: "input_file"; file_id?: string; filename?: string }
  | { type: "output_text"; text: string };

/** Marks an attachment whose upload has not returned a file id yet. Shared so
 * the writer that mints the sentinel and the readers that strip it can't drift. */
export const PENDING_FILE_PREFIX = "pending:";

/**
 * Only inline image bytes may become an `<img src>`. A remote URL from an
 * imported transcript would make every viewer's browser fetch attacker-chosen
 * content on load, so it renders as a placeholder instead.
 */
const RENDERABLE_IMAGE_URL = /^data:image\//i;

/** How an {@link ImageContentBlock} should be rendered. */
export type ImagePreview =
  | { kind: "pending"; label: string }
  | { kind: "uploaded"; fileId: string; alt: string }
  | { kind: "inline"; src: string; alt: string }
  | { kind: "unavailable"; label: string };

/**
 * A transcript field is only usable when it really holds a string. An imported
 * or third-party-written rollout is copied verbatim, so any type can land here.
 */
function asText(value: unknown): string | undefined {
  return typeof value === "string" ? value : undefined;
}

/**
 * Resolve how one image block renders, tolerating every shape the transcript
 * can hold.
 *
 * :param block: The `input_image` block to render.
 * :returns: The preview variant for it, never throwing on a partial block.
 */
export function imagePreview(block: ImageContentBlock): ImagePreview {
  const fileId = asText(block.file_id);
  const imageUrl = asText(block.image_url);
  const filename = asText(block.filename);
  if (fileId?.startsWith(PENDING_FILE_PREFIX)) {
    return { kind: "pending", label: filename ?? fileId.slice(PENDING_FILE_PREFIX.length) };
  }
  if (fileId) return { kind: "uploaded", fileId, alt: filename ?? fileId };
  if (imageUrl && RENDERABLE_IMAGE_URL.test(imageUrl)) {
    return { kind: "inline", src: imageUrl, alt: filename ?? "Attached image" };
  }
  return { kind: "unavailable", label: filename ?? "Unavailable image" };
}

/**
 * True for a text block that really carries text. An imported transcript's
 * `text` can hold any type; such a block contributes no text at all rather
 * than "[object Object]".
 */
export function isTextBlock(
  block: MessageContentBlock,
): block is Extract<MessageContentBlock, { type: "input_text" }> {
  return block.type === "input_text" && typeof block.text === "string";
}

/**
 * Label for an attachment chip, tolerating every shape the transcript can
 * hold — a field that isn't a string carries no label and falls through.
 *
 * :param block: The attachment block to label.
 * :returns: A string safe to render, never a raw transcript value.
 */
export function attachmentLabel(block: { file_id?: string; filename?: string }): string {
  return asText(block.filename) ?? asText(block.file_id) ?? "Attachment";
}

/**
 * Pair each attachment with a stable render key.
 *
 * Every field on an attachment block is optional and the same file can be
 * attached twice, so neither the block nor its identity alone is unique. The
 * key is that identity — bounded, because an inline image's data URI runs to
 * megabytes — plus an occurrence counter.
 *
 * :param items: Attachments in the order they render.
 * :param identify: Identity of one attachment, if it carries any.
 * :returns: The attachments, each paired with a key unique within the list.
 */
export function keyedAttachments<T>(
  items: T[],
  identify: (item: T) => string | undefined,
): { key: string; item: T }[] {
  const seen = new Map<string, number>();
  return items.map((item) => {
    // A block field that isn't a string carries no usable identity; the
    // occurrence counter still keys such attachments apart.
    const identity = (asText(identify(item)) ?? "attachment").slice(0, MAX_KEY_LENGTH);
    const occurrence = seen.get(identity) ?? 0;
    seen.set(identity, occurrence + 1);
    return { key: occurrence === 0 ? identity : `${identity}#${occurrence}`, item };
  });
}

/** Cap on the identity a render key is built from. */
const MAX_KEY_LENGTH = 96;

/** A single tool call paired with its result. Mirrors `ToolExecution`. */
export interface ToolExecution {
  name: string;
  arguments: Record<string, unknown>;
  argsSummary: string;
  callId: string;
  agentName: string;
  /** "server" or "client". */
  executedBy: "server" | "client";
  /** Tool output text, or `null` if not yet available. */
  output: string | null;
}

// ── Response lifecycle ───────────────────────────────────

/** The response has started. */
export interface ResponseStartBlock {
  type: "response_start";
  ctx: BlockContext;
  /** Agent model name, e.g. "coder". */
  model: string;
  /** Server-assigned response ID. */
  responseId: string;
  /**
   * Server-assigned conversation ID. Populated from
   * `event.response.conversation.id` on the `response.created` SSE
   * event — this is the earliest the server tells us which
   * conversation the response belongs to. Null on synthetic blocks or
   * paths where the server doesn't include the conversation field.
   */
  conversationId: string | null;
}

// ── User input (web only — not in the Python SDK) ─────

/**
 * A user message item, surfaced as a block.
 *
 * Emitted by `itemsToBlocks` when hydrating history from
 * `/v1/conversations/:id/items`, and by the chat store at send-time
 * as an optimistic insert so the user's bubble appears instantly.
 * The session SSE stream does NOT emit `user_message` blocks — the
 * `session.input.consumed` event fires when the server persists the
 * input, but the store consumes it to backfill the optimistic block's
 * `itemId` rather than producing a new block. Result: exactly one
 * `user_message` block per send, owned by the optimistic insert and
 * backfilled in place.
 *
 * This block exists in web only; the Python SDK's `BlockStream`
 * never produces it (its consumers — terminal frontends — render the
 * user input directly, not as a block).
 */
export interface UserMessageBlock {
  type: "user_message";
  ctx: BlockContext;
  /** Same shape as `MessageItem.content` from the items API. */
  content: MessageContentBlock[];
  /**
   * Stable React key for the rendered bubble, set ONLY when this block
   * was promoted from an optimistic `pendingUserMessages` entry on
   * `session.input.consumed`. It carries that entry's client temp id so
   * the bubble keeps the SAME key across the optimistic→committed swap —
   * otherwise the key would change (`user:pend_N` → `user:item_id`),
   * remounting the node and producing a visible flink on every message.
   * Absent on blocks hydrated from history (`items`), which mount fresh.
   */
  stableKey?: string;
  /** What sent the message when no human typed it, e.g. `"loop"` for a /loop run. */
  origin?: string;
}

// ── Tool calls ───────────────────────────────────────────

/** A batch of tool calls from one iteration. */
export interface ToolGroup {
  type: "tool_group";
  ctx: BlockContext;
  executions: ToolExecution[];
  iteration: number;
}

/** A tool result, emitted after the tool executes. */
export interface ToolResultBlock {
  type: "tool_result";
  ctx: BlockContext;
  name: string;
  callId: string;
  agentName: string;
  output: string;
}

/** A provider-native tool output (web_search, mcp, etc.). */
export interface NativeToolBlock {
  type: "native_tool";
  ctx: BlockContext;
  /** Provider tool type, e.g. "web_search_call". */
  toolType: string;
  /** Human-readable label for display, e.g. "search". */
  label: string;
  /** Raw provider data dict. */
  data: Record<string, unknown>;
}

/**
 * A Claude Code slash-command invocation from the embedded TUI.
 * Rendered as a compact "skill invoked" row. web only — the
 * Python SDK's BlockStream has no corresponding event (terminal
 * frontends render slash commands via their own TUI).
 */
export interface SlashCommandBlock {
  type: "slash_command";
  ctx: BlockContext;
  /**
   * `"skill"` for plugin/Skill invocations, `"command"` for surfaced
   * CLI built-ins (`/effort`, `/clear`, `/compact`, `/model`,
   * `/ultrareview`). Drives the card's prefix label and icon.
   */
  kind: "skill" | "command";
  /** Command name with leading `/` stripped, e.g. `dev-productivity:simplify`. */
  name: string;
  /** Raw `<command-args>` text; empty when invoked with no args. */
  arguments: string;
  /** `<local-command-stdout>` text, or null when absent. */
  output: string | null;
}

/** Hide the internal native-wrapper namespace added to bundled skills. */
export function slashCommandDisplayName(name: string): string {
  const separator = name.indexOf(":");
  if (separator < 0 || !nativeCodingAgentForAgentName(name.slice(0, separator))) return name;
  return name.slice(separator + 1) || name;
}

/**
 * Reconstruct the literal composer text a skill invocation came from,
 * e.g. `/review-pr 123 focus on auth`. A skill's `slash_command`
 * receipt is the only transcript record of the user's send (the typed
 * text is consumed into a hidden `<skill>` meta message), so both
 * block funnels re-materialize it as a user bubble next to the
 * Skill indicator.
 */
export function slashCommandEchoText(name: string, args: string): string {
  const displayName = slashCommandDisplayName(name);
  return args ? `/${displayName} ${args}` : `/${displayName}`;
}

/**
 * Item id for the synthesized user-echo block. Derived from the
 * receipt's id (not invented per arrival) so the live-stream copy and
 * the snapshot/history copy of the same receipt dedupe by
 * `ctx.itemId` on reconcile.
 */
export function slashCommandEchoItemId(slashItemId: string): string {
  return `${slashItemId}:user`;
}

/**
 * An intelligent-model-router decision, rendered as a standalone muted
 * chip at its transcript position (turn start). Display-only — the
 * server keeps the matching `routing_decision` item out of the model's
 * history.
 */
export interface RoutingDecisionBlock {
  type: "routing_decision";
  ctx: BlockContext;
  /** Routing identity (harness, scope, decision id …); absent on legacy rows. */
  routing?: RoutingDecisionExtras;
  /** Model id the router chose, e.g. `databricks-claude-opus-4-8`. */
  model: string;
  /** `true` when the brain ran on `model`; `false` = "would have picked". */
  applied: boolean;
  /** The router's one-line rationale; empty string when absent. */
  rationale: string;
  /** Sub-agent name when mirrored into the parent session; undefined otherwise. */
  agent?: string;
}

export interface TerminalCommandBlock {
  type: "terminal_command";
  submission?: TerminalCommandSubmission;
  ctx: BlockContext;
  /** `"input"` for the command line; `"output"` for stdout/stderr. */
  kind: "input" | "output";
  /** The raw command string; set when `kind="input"`. */
  input: string | null;
  /** Captured stdout; set when `kind="output"`. */
  stdout: string | null;
  /** Captured stderr; set when `kind="output"`. */
  stderr: string | null;
}

export function isTerminalCommandInput(
  block: AnyBlock,
): block is TerminalCommandBlock & { kind: "input"; input: string } {
  return (
    block.type === "terminal_command" &&
    block.kind === "input" &&
    block.input !== null &&
    block.input.trim().length > 0
  );
}

// ── Text ─────────────────────────────────────────────────

/** A flushed chunk of streamed text. */
export interface TextChunk {
  type: "text_chunk";
  ctx: BlockContext;
  text: string;
}

/** Complete text from a text-streaming section. */
export interface TextDone {
  type: "text_done";
  ctx: BlockContext;
  fullText: string;
  hasCodeBlocks: boolean;
  /** True when this persisted assistant text came from an interrupted turn. */
  interrupted?: boolean;
  /** Harness label for the message, when the harness reports one (Codex). */
  phase?: AssistantMessagePhase;
  /** UI-only marker for a provisional native preview with missing live output. */
  previewInterrupted?: boolean;
  /** Last native chunk index rendered in this provisional preview. */
  streamIndex?: number;
}

// ── Reasoning ────────────────────────────────────────────

/** Reasoning has started — show a thinking indicator. */
export interface ReasoningStartBlock {
  type: "reasoning_start";
  ctx: BlockContext;
  /**
   * The persisted item a delta-streamed section turned out to be. Kept out of
   * `ctx.itemId` so reconnect and dedupe still treat the streamed section as in flight.
   */
  streamedItemId?: string;
}

/**
 * An incremental reasoning chunk — analog of `TextChunk`.
 *
 * Emitted while reasoning is still in progress so renderers can
 * show live progress (e.g. Codex's command/reasoning stream during
 * the long tool-call window). The eventual `ReasoningBlock` is
 * suppressed when any chunks were emitted, to avoid the formatter
 * re-rendering the same text as a summary panel.
 */
export interface ReasoningChunk {
  type: "reasoning_chunk";
  ctx: BlockContext;
  text: string;
}

/**
 * A completed reasoning/thinking block.
 *
 * Emitted only when no `ReasoningChunk` was streamed for this
 * reasoning section. Carries the full accumulated reasoning so
 * non-streaming renderers (logs, web UIs that prefer cards) still
 * get a single summary block.
 */
export interface ReasoningBlock {
  type: "reasoning_block";
  ctx: BlockContext;
  reasoningText: string;
  summaryText: string;
}

// ── Status ───────────────────────────────────────────────

/**
 * An error during the response.
 *
 * `message` may be empty when the server emitted `response.error`
 * without populating it — renderers should fall back to `code` so the
 * user sees at least the error classification instead of a blank
 * panel.
 */
export interface ErrorBlock {
  type: "error";
  ctx: BlockContext;
  message: string;
  /** `"info"` renders as a neutral notice pill instead of a destructive error. */
  level?: "error" | "info";
  /** Where the error originated, e.g. "llm". */
  source: string;
  /** Machine-readable error code, e.g. "llm_auth_failed". Empty when omitted. */
  code: string;
  /**
   * Optional friendly headline naming what went wrong, e.g. "Claude Code
   * can't run as root". Present when the runner classified the failure;
   * lets the banner show a clear title instead of the raw `code`.
   */
  title?: string;
  /** Optional one/two-sentence explanation of why it failed. Paired with `title`. */
  cause?: string;
  /** Optional concrete next step to fix it, e.g. a command to run. */
  remediation?: string;
  /**
   * The send behind a client-only card whose POST got no answer: the message
   * may still arrive, and its commit retracts the card. `text` is set on a
   * native terminal, whose mirrored message carries no stable id.
   */
  unansweredSend?: { stableId: string; text?: string };
  /** A client-only card for a failure carried only by a `failed` session status. */
  fromSessionStatus?: true;
}

/**
 * Extract the optional structured failure fields (`title` / `cause` /
 * `remediation`), naming the agent for otherwise unclassified turn errors.
 * Capture the name with the failure so later agent switches cannot relabel it.
 */
export function structuredErrorFields(
  src: {
    code?: string | null;
    source?: string | null;
    level?: "error" | "info";
    title?: string | null;
    cause?: string | null;
    remediation?: string | null;
  } | null,
  agentName?: string | null,
): Pick<ErrorBlock, "title" | "cause" | "remediation"> {
  const out: Pick<ErrorBlock, "title" | "cause" | "remediation"> = {};
  if (src?.title) out.title = src.title;
  if (!out.title && src?.level !== "info" && isAgentTurnError(src) && agentName?.trim()) {
    const rootName = agentRootName(agentName.trim());
    const displayName =
      nativeCodingAgentForAgentName(rootName)?.displayName ?? capitalizeAgentName(rootName);
    out.title = `${displayName} ran into an error during this turn.`;
  }
  if (src?.cause) out.cause = src.cause;
  if (src?.remediation) out.remediation = src.remediation;
  return out;
}

function isAgentTurnError(src: { code?: string | null; source?: string | null } | null): boolean {
  if (src?.source === "tool") return false;
  const code = src?.code ?? "";
  if (AGENT_TURN_ERROR_CODES.has(code)) return true;
  // Keep specific diagnoses and infrastructure failures in their existing words.
  if (
    SPECIFIC_ERROR_CODES.has(code) ||
    /^(?:runner_|host_|workspace_|terminal_|required_terminal_|native_terminal_)/.test(code)
  ) {
    return false;
  }
  return src?.source === "harness" || src?.source === "llm" || src?.source === "execution";
}

const AGENT_TURN_ERROR_CODES = new Set([
  "native_turn_error",
  "codex_turn_error",
  "executor_error",
  "unknown_error",
  "response_failed",
  "RuntimeError",
]);

const SPECIFIC_ERROR_CODES = new Set([
  "connection_error",
  "context_length_exceeded",
  "output_limit_exceeded",
  "rate_limit_exceeded",
  "codex_thread_reset",
  "session_agent_missing",
  "harness_not_configured",
  "internal_error",
  "wrong_replica",
  "native_policy_not_enforced",
  "model_change_not_applied",
  "claude_prompt_pending",
  "claude_terminal_dialog_open",
  "claude_input_box_occupied",
  "claude_composer_not_cleared",
  "claude_message_not_accepted",
  "claude_terminal_not_ready",
  "claude_terminal_exited",
  "claude_terminal_not_advertised",
]);

/** The server is retrying. */
export interface RetryBlock {
  type: "retry";
  ctx: BlockContext;
  /** What is being retried, e.g. "tool". */
  source: string;
  attempt: number;
  maxAttempts: number;
  delaySeconds: number;
  /** Tool being retried when `source` is "tool". */
  toolName?: string;
  /** Classified failure being retried, e.g. "safety_check_unavailable". */
  errorCode?: string;
  errorMessage?: string;
}

/**
 * Compaction is in flight — the LLM summarization has started but
 * not yet finished. Emitted from `response.compaction.in_progress`.
 * Replaced in the render layer by `CompactionBlock` once
 * `response.compaction.completed` arrives.
 */
export interface CompactionInProgressBlock {
  type: "compaction_loading";
  ctx: BlockContext;
  /**
   * Unix epoch seconds when the server first saw this compaction in
   * progress — the authoritative anchor for the elapsed counter. Absent
   * when the emitter doesn't track it (fall back to client receive time).
   */
  startedAtS?: number;
}

/** Conversation compaction finished. Emitted from `response.compaction.completed`. */
export interface CompactionBlock {
  type: "compaction";
  ctx: BlockContext;
}

/** A file artifact produced by the agent. */
export interface FileBlock {
  type: "file";
  ctx: BlockContext;
  fileId: string;
  filename: string | null;
}

/** A policy denied the user's input or the LLM call. */
export interface PolicyDeniedBlock {
  type: "policy_denied";
  ctx: BlockContext;
  /** Human-readable reason from the policy engine. */
  reason: string;
  /** Which phase fired: "request", "llm_request", etc. */
  phase: string;
}

/** The response reached a terminal state. */
export interface ResponseEndBlock {
  type: "response_end";
  ctx: BlockContext;
  /** Terminal status, e.g. "completed" or "failed". */
  status: string;
  /** The full response object, or `null`. */
  response: Response | null;
}

/**
 * An MCP-shape elicitation request, surfaced as an inline approval
 * prompt. Emitted from `response.elicitation_request` SSE events
 * (policy ASK round-trips). The user accepts or rejects via the
 * approval card; the store calls `approve()` on
 * `POST /v1/sessions/{id}/events` to resolve the parked tool.
 *
 * The `status` field is locally mutable — flips to `"responded"`
 * (with `response` populated) when the user submits. There is no
 * server-emitted "elicitation resolved" event; the agent simply
 * resumes (or refuses) and emits whatever the policy outcome
 * dictates as the next stream events.
 */
export interface ElicitationBlock {
  nativeDelivery?: NativePermissionDelivery;
  /** Positive native resolution evidence; snapshot absence alone is insufficient. */
  nativeDeliveryResolved?: boolean;
  type: "elicitation";
  ctx: BlockContext;
  elicitationId: string;
  /** False when the agent keeps working while the card waits, e.g. a Codex async question. */
  isBlocking?: false;
  /** A prompt only the agent's terminal shows: it's answered there, not on this card. */
  terminalPrompt?: true;
  /**
   * Session whose resolve endpoint should receive the verdict.
   * Present when a child/sub-agent prompt is mirrored into an
   * ancestor chat; null/undefined means use the active session.
   */
  targetSessionId?: string | null;
  /** Human-readable message describing what's being gated. */
  message: string;
  /** "input" | "tool_call" | "tool_result" | "output". */
  phase: string;
  /** Name of the deciding policy (informational). */
  policyName: string;
  /** Truncated snapshot of the gated content. */
  contentPreview: string;
  /** A restricted-JSON-Schema form. `{}` for a binary accept/decline. */
  requestedSchema: Record<string, unknown>;
  /** Standalone approval page URL when ``mode === "url"``. */
  url?: string | null;
  /**
   * Local UI state — `"responded"` after the user submits via this
   * card OR after the chat store auto-resolves it (the matching
   * function call's `output_item.done` arrived while still pending,
   * meaning Claude proceeded via the TUI prompt). The auto-resolve
   * path sets `response.action` to `"auto_resolved"` so the card
   * renders a neutral "Resolved elsewhere" pill rather than the
   * Approved/Rejected pair that would imply a verdict the UI never
   * actually received.
   */
  status: "pending" | "responded";
  /**
   * What the user submitted, or `null` while still pending.
   * ``content`` is the optional MCP ``ElicitResult.content`` —
   * populated for multi-choice elicitations (AskUserQuestion) so
   * the responded card can render "Selected: <label>" rather than
   * a generic "Approved" pill, and for the "Accept & allow all
   * edits" action (`{allow_all_edits: true}`) so the responded card
   * can show that the session switched to auto-accept-edits mode.
   */
  response: {
    action: "accept" | "decline" | "cancel" | "auto_resolved";
    /**
     * Refines `auto_resolved`: `"unanswered"` means the server cleared
     * the prompt because the hook stopped waiting before anyone
     * answered, so the card says the prompt expired and how to resume.
     */
    reason?: "unanswered";
    content?: Record<string, unknown>;
    _meta?: Record<string, unknown>;
  } | null;
  /** The last verdict the server didn't take, kept for Retry; null once a send starts. */
  sendFailure?: ApprovalSendFailure | null;
  /**
   * Structured AskUserQuestion payload — present when the gated
   * tool is Claude's built-in AskUserQuestion. ApprovalCard reads
   * this in preference to parsing the (truncated)
   * ``contentPreview`` JSON. Optional/null for every other
   * elicitation.
   */
  askUserQuestion?: Record<string, unknown> | null;
  /** For a workflow question, the ID of the plan step it's about. */
  journalStep?: string;
  /**
   * Full ExitPlanMode tool_input (untruncated) — present when the
   * gated tool is Claude's built-in ExitPlanMode. ApprovalCard
   * renders the ``plan`` markdown as a plan-review card.
   * Optional/null for every other elicitation.
   */
  exitPlanMode?: Record<string, unknown> | null;
  /** Claude-native file-edit prompts only: the full tool call, so the card can show a diff. */
  fileEdit?: FileEditRequest | null;
  /**
   * Structured Codex command-approval payload. Present for
   * codex-native command approvals so the card can show command,
   * working directory, and reason without exposing transport ids.
   */
  /** Working directory the gated tool runs in, when the producer sent one (Claude prompts). */
  cwd?: string | null;
  codexCommand?: {
    command: string;
    cwd: string | null;
    reason: string | null;
    execPolicyAmendment: string[] | null;
    requestFingerprint?: string | null;
  } | null;
  /**
   * Claude-native edit-tool prompts only: when true, the card renders
   * an "Accept & allow all edits" button that switches the session
   * into Claude Code's ``acceptEdits`` mode on accept (the web
   * equivalent of the native shift+tab toggle). Absent/false for all
   * other elicitations, so the button never appears where the mode
   * switch is a no-op.
   */
  allowAllEdits?: boolean;
  /**
   * Eligible Claude-native tool prompts: when true, the card offers an
   * "Approve & switch to auto mode" button (accept + session-scoped
   * ``setMode(auto)``). Absent/false for all other elicitations.
   */
  allowAutoMode?: boolean;
  /** Native directories the user may explicitly allow for this session. */
  permissionDirectories?: string[];
  /**
   * Claude-native non-edit tool prompts only: present when the card
   * should render an "Approve & don't ask again for <host|tool>" button
   * that installs a session-scoped allow rule on accept (the web
   * equivalent of the native TUI's "don't ask again" option). ``tool``
   * is the gated tool; ``host`` is the WebFetch domain when present.
   * Absent/null for all other elicitations.
   */
  rememberScope?: RememberScope | null;
  /** Codex-native MCP approval persistence modes advertised by the request. */
  codexPersistModes?: CodexPersistMode[];
  /**
   * Agy-native permission prompts only: the action description and
   * advertised always-allow persist pattern agy's own prompt shows, so
   * the card can render them. Null for every other elicitation.
   */
  agyPermission?: AgyPermission | null;
}

/** Union of all block types. */
export type AnyBlock =
  | ResponseStartBlock
  | UserMessageBlock
  | ToolGroup
  | ToolResultBlock
  | NativeToolBlock
  | SlashCommandBlock
  | RoutingDecisionBlock
  | TerminalCommandBlock
  | TextChunk
  | TextDone
  | ReasoningStartBlock
  | ReasoningChunk
  | ReasoningBlock
  | ErrorBlock
  | RetryBlock
  | CompactionInProgressBlock
  | CompactionBlock
  | FileBlock
  | ElicitationBlock
  | PolicyDeniedBlock
  | ResponseEndBlock;

/** The transcript items a block shows: its own, or the one its streamed reasoning became. */
export function itemIdsShownBy(block: AnyBlock): string[] {
  const ids = block.ctx.itemId === null ? [] : [block.ctx.itemId];
  if (block.type === "reasoning_start" && block.streamedItemId) ids.push(block.streamedItemId);
  return ids;
}

// Snapshot item ids include entries the renderer drops; live blocks extend that order.
export function orderedTranscriptItemIds(loadedItemIds: string[], blocks: AnyBlock[]): string[] {
  const ids = new Set(loadedItemIds);
  for (const block of blocks) {
    for (const id of itemIdsShownBy(block)) ids.add(id);
  }
  return [...ids];
}

/** Whether a block is a pending card that parks the agent's turn until it is answered. */
export function isPendingBlockingElicitation(block: AnyBlock): boolean {
  return block.type === "elicitation" && block.status === "pending" && block.isBlocking !== false;
}

/**
 * The plan step a workflow question is about, when it's `sessionId`'s own
 * question rather than a mirrored sub-agent's; null for any other prompt.
 */
export function workflowQuestionStep(
  question: { phase: string; journalStep?: string; targetSessionId?: string | null },
  sessionId: string | null,
): string | null {
  if (question.phase !== WORKFLOW_QUESTION_PHASE || !question.journalStep) return null;
  const own = question.targetSessionId == null || question.targetSessionId === sessionId;
  return own ? question.journalStep : null;
}

/** `sessionId`'s pending workflow questions, as `[step ID, elicitation ID]`, oldest first. */
export function pendingWorkflowQuestions(
  blocks: readonly AnyBlock[],
  sessionId: string | null,
): [string, string][] {
  return blocks.flatMap((block): [string, string][] => {
    if (block.type !== "elicitation" || block.status !== "pending") return [];
    const step = workflowQuestionStep(block, sessionId);
    return step === null ? [] : [[step, block.elicitationId]];
  });
}

/** Like `hasPendingOwnElicitation`, but only for a card answered in the chat, not in the terminal. */
export function hasPendingOwnChatAnswer(
  blocks: readonly AnyBlock[],
  sessionId: string | null,
): boolean {
  return hasPendingOwnElicitation(
    blocks.filter((block) => !(block.type === "elicitation" && block.terminalPrompt)),
    sessionId,
  );
}

/** Whether a pending blocking card answers `sessionId`'s own prompt, not a mirrored sub-agent's. */
export function hasPendingOwnElicitation(
  blocks: readonly AnyBlock[],
  sessionId: string | null,
): boolean {
  return blocks.some(
    (b) =>
      b.type === "elicitation" &&
      isPendingBlockingElicitation(b) &&
      (b.targetSessionId == null || b.targetSessionId === sessionId),
  );
}

/**
 * Item-id prefix marking a provisional, in-flight assistant-text block —
 * a live-streaming preview that lives in `blocks` until its authoritative
 * `text_done` replaces it. Never a real server item id.
 */
export const LIVE_ITEM_PREFIX = "live:";

/**
 * Response-id prefix the block stream stamps on an elicitation that has
 * no turn to anchor to — a REQUEST-phase gate on the user's prompt, or a
 * terminal-driven harness that never opened a response. Such a card is
 * its own bubble and sits BELOW the message it gated; a card carrying a
 * real turn id belongs to that turn instead.
 */
export const ELICITATION_RESPONSE_PREFIX = "elicit_";

/**
 * Item id for the answered question / plan card history rebuilds from a
 * gated tool call. Derived from the call's own item id so the card keys
 * stably across re-hydrations without colliding with the tool row for
 * the same call.
 */
export function answeredElicitationItemId(callItemId: string): string {
  return `${callItemId}:answer`;
}
