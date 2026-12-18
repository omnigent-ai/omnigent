// A sub-agent's agent type and model, as shown on spawn cards, the Agents rail,
// and the sub-agent header and composer. Values a harness did not report stay
// null so their badge is hidden rather than guessed.

/** Tool names that spawn a sub-agent, mapped to the argument keys naming its type. */
const SPAWN_TOOL_TYPE_KEYS: Record<string, readonly string[]> = {
  // Claude Code's sub-agent tool (renamed from Task to Agent).
  Task: ["subagent_type"],
  Agent: ["subagent_type"],
  // OpenCode's sub-agent tool.
  task: ["subagent_type"],
  // Codex's collaboration tool.
  spawn_agent: ["agent_type", "agent_role"],
  // Antigravity names the type on the spec, or on the first of several.
  invoke_subagent: ["typeName", "TypeName", "agent_type"],
  // Omnigent's named spawn form; the by-session-id form spawns nothing.
  sys_session_send: ["agent"],
};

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

/** Omnigent's `sys_session_send` nests options in `args`, as an object or JSON text. */
function nestedSendArgs(args: Record<string, unknown>): Record<string, unknown> {
  let nested = args.args;
  if (typeof nested === "string") {
    try {
      nested = JSON.parse(nested) as unknown;
    } catch {
      return {};
    }
  }
  return nested && typeof nested === "object" && !Array.isArray(nested)
    ? (nested as Record<string, unknown>)
    : {};
}

/**
 * Read the agent type and model a spawn tool call asked for.
 *
 * These are the requested values from the call's arguments. A call that
 * names no model leaves `model` null: the child inherits or uses its default,
 * which only the spawned session can report.
 *
 * @param toolName - Tool name, e.g. `"Task"` or `"spawn_agent"`.
 * @param args - The call's parsed arguments.
 * @returns The requested identity, or null when the tool is not a spawn tool.
 */
export function spawnRequestIdentity(
  toolName: string,
  args: Record<string, unknown>,
): SubagentIdentity | null {
  const typeKeys = SPAWN_TOOL_TYPE_KEYS[toolName];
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
  const modelSource = toolName === "sys_session_send" ? nestedSendArgs(args) : args;
  const requestedModel = nonEmptyString(modelSource.model);
  const model =
    requestedModel !== null && !INHERIT_MODEL_VALUES.has(requestedModel.toLowerCase())
      ? requestedModel
      : null;
  return agentType === null && model === null ? null : { agentType, model };
}

/**
 * Reduce a model id to a comparable form, ignoring gateway and provider
 * prefixes, release-date and context-window suffixes, and case.
 */
function comparableModel(model: string): string {
  let id = model.trim().toLowerCase();
  const slash = id.lastIndexOf("/");
  if (slash >= 0) id = id.slice(slash + 1);
  if (id.startsWith("databricks-")) id = id.slice("databricks-".length);
  return id.replace(/\[[^\]]*\]$/, "").replace(/-\d{8}$/, "");
}

/**
 * Whether a sub-agent runs on the same model as its parent.
 *
 * @param model - The sub-agent's model, e.g. `"databricks-claude-opus-4-8"`.
 * @param parentModel - The parent's model, e.g. `"claude-opus-4-8"`.
 * @returns True when both are known and name the same model.
 */
export function isInheritedModel(
  model: string | null | undefined,
  parentModel: string | null | undefined,
): boolean {
  if (!model || !parentModel) return false;
  return comparableModel(model) === comparableModel(parentModel);
}

/**
 * Join the known parts of a sub-agent's identity for secondary text, skipping
 * empty parts and a part that repeats the one before it.
 *
 * @param parts - E.g. `["Claude Code", "general-purpose", "haiku"]`.
 * @returns E.g. `"Claude Code · general-purpose · haiku"`; null when no part is known.
 */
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
