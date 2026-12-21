// A sub-agent's agent type and model, as shown on spawn cards, the Agents rail,
// and the sub-agent header and composer. Values a harness did not report stay
// null so their badge is hidden rather than guessed.

import { comparableModelId } from "./codexNativeModels";
import type { Session } from "./types";

/** Tool names that spawn a sub-agent, mapped to the argument keys naming its type. */
const SPAWN_TOOL_TYPE_KEYS = new Map<string, readonly string[]>([
  // Claude Code's sub-agent tool; older versions name it Task.
  ["Task", ["subagent_type"]],
  ["Agent", ["subagent_type"]],
  // OpenCode's sub-agent tool.
  ["task", ["subagent_type"]],
  // Codex's collaboration tool.
  ["spawn_agent", ["agent_type", "agent_role"]],
  // Antigravity names the type on the spec, or on the first of several.
  ["invoke_subagent", ["typeName", "TypeName", "agent_type"]],
  // Omnigent's named spawn form; the by-session-id form spawns nothing.
  ["sys_session_send", ["agent"]],
]);

/** Omnigent's MCP server name for its own spawn tool, as MCP clients call it. */
const OMNIGENT_MCP_SEND = "mcp__omnigent__sys_session_send";

/** Requested model values that mean "use the parent's model". */
const INHERIT_MODEL_VALUES = new Set(["inherit", "default"]);

export interface SubagentIdentity {
  /** Agent type, e.g. `"general-purpose"`; null when not reported. */
  agentType: string | null;
  /** Model id or alias, e.g. `"haiku"` or `"claude-haiku-4-5"`; null when not reported. */
  model: string | null;
}

function nonEmptyString(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function firstStringAt(record: Record<string, unknown>, keys: readonly string[]): string | null {
  for (const key of keys) {
    const value = nonEmptyString(record[key]);
    if (value !== null) return value;
  }
  return null;
}

/** Omnigent's `sys_session_send` options; a string `args` is the message itself. */
function sendOptions(args: Record<string, unknown>): Record<string, unknown> {
  const options = args.args;
  return options && typeof options === "object" && !Array.isArray(options)
    ? (options as Record<string, unknown>)
    : {};
}

/**
 * Read the agent type and model a spawn tool call asked for.
 *
 * These are the requested values from the call's arguments. A call that
 * names no model leaves `model` null: the child inherits or uses its default,
 * which only the spawned session can report.
 *
 * @param rawToolName - Tool name, e.g. `"Task"`, `"spawn_agent"` or
 *   `"mcp__omnigent__sys_session_send"`.
 * @param args - The call's parsed arguments.
 * @returns The requested identity, or null when the tool is not a spawn tool.
 */
export function spawnRequestIdentity(
  rawToolName: string,
  args: Record<string, unknown>,
): SubagentIdentity | null {
  const toolName = rawToolName === OMNIGENT_MCP_SEND ? "sys_session_send" : rawToolName;
  const typeKeys = SPAWN_TOOL_TYPE_KEYS.get(toolName);
  if (typeKeys === undefined) return null;
  if (toolName === "sys_session_send" && nonEmptyString(args.session_id) !== null) return null;
  let agentType = firstStringAt(args, typeKeys);
  if (agentType === null && toolName === "invoke_subagent") {
    const specs = args.subagents ?? args.Subagents;
    const first: unknown = Array.isArray(specs) ? specs[0] : undefined;
    if (first && typeof first === "object") {
      agentType = firstStringAt(first as Record<string, unknown>, typeKeys);
    }
  }
  const modelSource = toolName === "sys_session_send" ? sendOptions(args) : args;
  const requestedModel = nonEmptyString(modelSource.model);
  const model =
    requestedModel !== null && !INHERIT_MODEL_VALUES.has(requestedModel.toLowerCase())
      ? requestedModel
      : null;
  return agentType === null && model === null ? null : { agentType, model };
}

/**
 * Reduce a model id to a comparable form, ignoring provider and catalog
 * prefixes, release-date and context-window suffixes, and case.
 */
function comparableModel(model: string): string {
  const id = model.trim();
  const bare = comparableModelId(id.slice(id.lastIndexOf("/") + 1));
  return bare.replace(/\[[^\]]*\]$/, "").replace(/-\d{8}$/, "");
}

/**
 * Whether two model ids name the same model, e.g. a sub-agent's and its parent's.
 *
 * @param model - E.g. `"databricks-claude-opus-4-8"`.
 * @param otherModel - E.g. `"claude-opus-4-8"`.
 * @returns True when both are known and name the same model.
 */
export function isSameModel(
  model: string | null | undefined,
  otherModel: string | null | undefined,
): boolean {
  if (!model || !otherModel) return false;
  return comparableModel(model) === comparableModel(otherModel);
}

/**
 * The model a session runs, to mark its sub-agents' models as inherited. A
 * sub-agent's `llmModel` can be a configured default, so it uses its own
 * reported model and stays null while that is unknown.
 */
export function sessionOwnModel(
  session: Pick<Session, "parentSessionId" | "llmModel" | "subagentModel"> | null | undefined,
): string | null {
  if (!session) return null;
  return (session.parentSessionId ? session.subagentModel : session.llmModel) ?? null;
}

/** Join nonempty identity parts, omitting adjacent case-insensitive duplicates. */
export function subagentIdentityText(parts: readonly (string | null | undefined)[]): string | null {
  const kept: string[] = [];
  for (const part of parts) {
    const text = part?.trim();
    if (!text) continue;
    if (kept.length > 0 && kept[kept.length - 1].toLowerCase() === text.toLowerCase()) continue;
    kept.push(text);
  }
  return kept.length > 0 ? kept.join(" · ") : null;
}
