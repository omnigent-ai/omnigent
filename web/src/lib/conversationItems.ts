// TypeScript types mirroring the server's `ConversationItem` discriminated
// union, plus fetch helpers for cursor-paginated history loading.
//
// The server flattens the union — each item carries its type-
// specific fields directly alongside the common ones (`id`, `type`,
// `response_id`, `status`), with no nested `{type, data}` wrapper.
//
// Source of truth for the shape: `omnigent/entities/conversation.py`
// + `omnigent/server/routes/conversations.py:54-67` (`to_api_dict`).
//
// We model only the fields the renderer needs. Unknown future types are
// passed through silently as `BaseItem & Record<string, unknown>` so the
// translator can skip them without crashing.

import type { MessageContentBlock } from "./blocks";

export interface BaseItem {
  id: string;
  type: string;
  response_id: string;
  status: string;
  /** Server-side creation time (unix epoch seconds). Drives the
   *  completed-turn "Worked for" duration for reloaded history. */
  created_at?: number;
}

export interface MessageItem extends BaseItem {
  type: "message";
  role: "user" | "assistant";
  content: MessageContentBlock[];
  /** Agent name; assistant-only. Server alias for `agent`. */
  model?: string;
  /** Human author email; omitted for agent/tool/system items. */
  created_by?: string;
  /** Explicit user action, possibly server-expanded skill instructions.
   * Independent of is_meta; client-settable by convention, not a trust signal. */
  user_authored?: boolean;
  /** Message source, e.g. `"loop"`; used for display and pending-input reconciliation. */
  origin?: string;
  /** Hidden durable context such as injected skill instructions. */
  is_meta?: boolean;
  /** Assistant-only marker for durable partial text from an interrupted turn. */
  interrupted?: boolean;
  /** Native live-preview stream finalized by this persisted assistant message. */
  stream_message_id?: string;
  /** Assistant-only harness label as stored, e.g. Codex `commentary`; may be newer than this client. */
  phase?: string;
}

/** Codex `MessagePhase`: progress narration vs. (partial or final) answer text. */
export type AssistantMessagePhase = "commentary" | "partial_answer" | "final_answer";

/** Narrow an untrusted wire value to a known phase. */
export function assistantMessagePhase(value: unknown): AssistantMessagePhase | undefined {
  return value === "commentary" || value === "partial_answer" || value === "final_answer"
    ? value
    : undefined;
}

export interface FunctionCallItem extends BaseItem {
  type: "function_call";
  name: string;
  /** JSON string per OpenAI's Responses API spec; parse before use. */
  arguments: string;
  call_id: string;
  model?: string;
}

export interface FunctionCallOutputItem extends BaseItem {
  type: "function_call_output";
  call_id: string;
  output: string;
}

/**
 * Persisted error banner. Mirrors `response.error` so historical
 * hydration can render the same destructive banner as the live stream.
 */
export interface ErrorItem extends BaseItem {
  type: "error";
  source: string;
  code: string;
  message: string;
  /** `"info"` renders as a neutral notice pill instead of a destructive error. */
  level?: "error" | "info";
  /** Friendly headline for a classified failure. Present when the runner classified it. */
  title?: string;
  /** One/two-sentence explanation of why it failed. Paired with `title`. */
  cause?: string;
  /** Concrete next step to fix it, e.g. a command to run. */
  remediation?: string;
}

export interface ReasoningItem extends BaseItem {
  type: "reasoning";
  model: string;
  summary: { type: string; text: string }[];
  content?: { type: string; text: string }[];
}

/** The provider-native tool item types the runtime persists today. */
export const NATIVE_TOOL_ITEM_TYPES = new Set<string>([
  "web_search_call",
  "file_search_call",
  "code_interpreter_call",
  "computer_call",
  "image_generation_call",
  "mcp_call",
  "mcp_list_tools",
]);

/**
 * Native tool items carry provider-specific fields directly on the item
 * (no nested `data` slot — the whole item IS the data). The translator
 * forwards the whole record into `NativeToolBlock.data`.
 */
export type NativeToolItem = BaseItem & {
  type:
    | "web_search_call"
    | "file_search_call"
    | "code_interpreter_call"
    | "computer_call"
    | "image_generation_call"
    | "mcp_call"
    | "mcp_list_tools";
} & Record<string, unknown>;

export interface CompactionItem extends BaseItem {
  type: "compaction";
  summary?: string;
  last_item_id?: string;
  model?: string;
  token_count?: number;
}

/**
 * A Claude Code slash-command invocation from the embedded TUI's
 * JSONL transcript. Lives in NON_CONTENT_ITEM_TYPES server-side so
 * downstream LLMs don't see a phantom tool call.
 */
export interface SlashCommandItem extends BaseItem {
  type: "slash_command";
  /**
   * `"skill"` for plugin/Skill invocations, `"command"` for surfaced
   * CLI built-ins. Absent on items persisted before the field was
   * added — translator coerces missing/unknown values to `"skill"`.
   */
  kind?: "skill" | "command";
  /** Command name with leading `/` stripped, e.g. `dev-productivity:simplify`. */
  name: string;
  /** Raw `<command-args>` text; empty when invoked with no args. */
  arguments: string;
  /** `<local-command-stdout>` text; absent when no stdout (server strips via exclude_none). */
  output?: string;
  /** Harness/agent name — server alias for the `agent` field. */
  model?: string;
}

export interface TerminalCommandSubmission {
  pendingId?: string;
  stableId?: string;
}

/** Missing means legacy; an empty object explicitly consumed no web submission. */
export function terminalCommandSubmission(value: unknown): TerminalCommandSubmission | undefined {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return undefined;
  const record = value as Record<string, unknown>;
  return {
    ...(typeof record.pending_id === "string" ? { pendingId: record.pending_id } : {}),
    ...(typeof record.stable_id === "string" ? { stableId: record.stable_id } : {}),
  };
}

/**
 * A runner-side terminal command (`!cmd`) observed in a Claude Code
 * embedded TUI transcript. Two items per invocation: one `kind="input"`
 * (the command text) and one `kind="output"` (stdout + stderr).
 */
export interface TerminalCommandItem extends BaseItem {
  type: "terminal_command";
  submission?: { pending_id?: string; stable_id?: string };
  /** `"input"` for the command text; `"output"` for stdout/stderr. */
  kind: "input" | "output";
  /** The raw command string; present when `kind="input"`. */
  input?: string;
  /** Captured stdout; present when `kind="output"`. */
  stdout?: string;
  /** Captured stderr; present when `kind="output"`. */
  stderr?: string;
}

/**
 * An intelligent-model-router decision item. Display-only (server-side
 * NON_CONTENT_ITEM_TYPES), so the model never sees it; the web UI renders
 * it as a muted chip at its transcript position.
 */
export interface RoutingDecisionItem extends BaseItem {
  type: "routing_decision";
  /** Model id the router chose, e.g. `databricks-claude-opus-4-8`. */
  model: string;
  /** `true` when the brain ran on `model`; `false` = "would have picked". */
  applied: boolean;
  /** The router's one-line rationale. */
  rationale: string;
  /** Sub-agent name when mirrored into the parent session; undefined otherwise. */
  agent?: string;
}

/** Who produced an A2UI surface: a framework tool call or a managed MCP result. */
export interface A2uiProducer {
  kind: "tool" | "mcp";
  name: string;
}

/**
 * One accepted A2UI mutation batch for one surface instance. Display-only
 * (server-side NON_CONTENT_ITEM_TYPES); clients fold an instance's items in
 * `revision` order. A close is a mutation with `closed: true` and no messages.
 */
export interface A2uiSurfaceMutationItem extends BaseItem {
  type: "a2ui_surface_mutation";
  instance_id: string;
  surface_id: string;
  /** Starts at 1 and increments by 1 per mutation on the instance. */
  revision: number;
  op_id: string;
  owner_invocation_id: string | null;
  producer: A2uiProducer;
  title: string | null;
  catalog_id: string;
  /** `false` for MCP-produced surfaces, which are display-only. */
  interactive: boolean;
  closed: boolean;
  /** A2UI v1.0 messages (`createSurface` / `updateComponents` / `updateDataModel`). */
  messages: unknown[];
}

export type ConversationItem =
  | MessageItem
  | FunctionCallItem
  | FunctionCallOutputItem
  | ErrorItem
  | ReasoningItem
  | NativeToolItem
  | CompactionItem
  | SlashCommandItem
  | RoutingDecisionItem
  | TerminalCommandItem
  | A2uiSurfaceMutationItem
  | (BaseItem & Record<string, unknown>);

export function isMessageItem(item: ConversationItem): item is MessageItem {
  return item.type === "message";
}

export function isFunctionCallItem(item: ConversationItem): item is FunctionCallItem {
  return item.type === "function_call";
}

export function isFunctionCallOutputItem(item: ConversationItem): item is FunctionCallOutputItem {
  return item.type === "function_call_output";
}

export function isErrorItem(item: ConversationItem): item is ErrorItem {
  return item.type === "error";
}

export function isReasoningItem(item: ConversationItem): item is ReasoningItem {
  return item.type === "reasoning";
}

export function isNativeToolItem(item: ConversationItem): item is NativeToolItem {
  return NATIVE_TOOL_ITEM_TYPES.has(item.type);
}

export function isCompactionItem(item: ConversationItem): item is CompactionItem {
  return item.type === "compaction";
}

export function isSlashCommandItem(item: ConversationItem): item is SlashCommandItem {
  return item.type === "slash_command";
}

export function isRoutingDecisionItem(item: ConversationItem): item is RoutingDecisionItem {
  return item.type === "routing_decision";
}

export function isTerminalCommandItem(item: ConversationItem): item is TerminalCommandItem {
  return item.type === "terminal_command";
}

export function isA2uiSurfaceMutationItem(item: ConversationItem): item is A2uiSurfaceMutationItem {
  return item.type === "a2ui_surface_mutation";
}

/**
 * Reads an `a2ui_surface_mutation` item from wire JSON, for history pages and
 * live `output_item.done` frames alike. Returns null when a field the fold
 * depends on is malformed, so neither path renders a broken surface.
 */
export function readA2uiSurfaceMutationItem(
  raw: Record<string, unknown>,
): A2uiSurfaceMutationItem | null {
  const { id, instance_id, surface_id, revision, producer, messages } = raw;
  if (raw.type !== "a2ui_surface_mutation" || typeof id !== "string") return null;
  if (typeof instance_id !== "string" || !instance_id || typeof surface_id !== "string") {
    return null;
  }
  if (typeof revision !== "number" || !Number.isInteger(revision) || revision < 1) return null;
  if (!Array.isArray(messages) || producer === null || typeof producer !== "object") return null;
  const { kind, name } = producer as Record<string, unknown>;
  if ((kind !== "tool" && kind !== "mcp") || typeof name !== "string") return null;
  return {
    id,
    type: "a2ui_surface_mutation",
    response_id: typeof raw.response_id === "string" ? raw.response_id : "",
    status: typeof raw.status === "string" ? raw.status : "completed",
    ...(typeof raw.created_at === "number" ? { created_at: raw.created_at } : {}),
    instance_id,
    surface_id,
    revision,
    op_id: typeof raw.op_id === "string" ? raw.op_id : "",
    owner_invocation_id:
      typeof raw.owner_invocation_id === "string" ? raw.owner_invocation_id : null,
    producer: { kind, name },
    title: typeof raw.title === "string" ? raw.title : null,
    catalog_id: typeof raw.catalog_id === "string" ? raw.catalog_id : "",
    interactive: raw.interactive === true,
    closed: raw.closed === true,
    messages,
  };
}

// Cursor-paginated history fetching lives in `sessionsApi.ts`
// (`fetchSessionItemsPage`) so it shares the authenticated fetch
// wrapper and the windowed-load contract with the initial bind.
