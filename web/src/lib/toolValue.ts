// Generic presentation helpers for tool-call payloads, shared by the trigger
// row, the result line, and the expanded field view so all three read a
// payload the same way.

import { stripAnsi } from "@/lib/ansi";

const ACRONYMS: Record<string, string> = {
  ai: "AI",
  api: "API",
  cli: "CLI",
  csv: "CSV",
  db: "DB",
  html: "HTML",
  http: "HTTP",
  id: "ID",
  ids: "IDs",
  json: "JSON",
  llm: "LLM",
  mcp: "MCP",
  os: "OS",
  pdf: "PDF",
  pr: "PR",
  prs: "PRs",
  sdk: "SDK",
  sql: "SQL",
  ssh: "SSH",
  ui: "UI",
  uri: "URI",
  url: "URL",
  urls: "URLs",
};

/** Lowercased words of a snake_case, kebab-case, dotted, or camelCase identifier. */
export function identifierWords(identifier: string): string[] {
  return identifier
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .split(/[\s_.-]+/)
    .filter((word) => word.length > 0)
    .map((word) => word.toLowerCase());
}

/** `record[key]` for an own property only, so payload keys like `constructor` miss. */
export function ownValue<T>(record: Readonly<Record<string, T>>, key: string): T | undefined {
  return Object.hasOwn(record, key) ? record[key] : undefined;
}

/** Words as a sentence-case label: `["next", "run", "at"]` -> "Next run at". */
export function sentenceCase(words: string[]): string {
  return words
    .map((word, index) => {
      const acronym = ownValue(ACRONYMS, word);
      if (acronym !== undefined) return acronym;
      return index === 0 ? word.charAt(0).toUpperCase() + word.slice(1) : word;
    })
    .join(" ");
}

/** A payload key as a label: `todoList` -> "Todo list", `next_run_at` -> "Next run at". */
export function humanizeKey(key: string): string {
  const label = sentenceCase(identifierWords(key));
  return label.length > 0 ? label : key;
}

/** A tool output read as JSON when it is a JSON object or array, else as text. */
export type ParsedToolOutput =
  { kind: "json"; value: unknown; text: string } | { kind: "text"; text: string };

/**
 * Parse a tool output for display. Wrapped text is unwrapped first, so a tool
 * that returns JSON reads as that JSON rather than as escaped text: MCP
 * content blocks (`[{"type": "text", "text": "..."}]`) and Omnigent's
 * `{"result": "..."}` wrapper for a harness's non-JSON tool output.
 */
export function parseToolOutput(output: string): ParsedToolOutput {
  const json = parseJsonContainer(output);
  if (json === undefined) return { kind: "text", text: output };
  const wrapped = contentBlockText(json) ?? resultWrapperText(json);
  if (wrapped === null) return { kind: "json", value: json, text: output };
  const inner = parseJsonContainer(wrapped);
  return inner === undefined
    ? { kind: "text", text: wrapped }
    : { kind: "json", value: inner, text: wrapped };
}

/**
 * The text of a `{"content": [...blocks]}` tool result, as SDK Pi stores its own
 * tools' results, or `null` when `value` is not one or reports an error.
 */
export function contentEnvelopeText(value: unknown): string | null {
  if (!isRecord(value) || value.isError === true) return null;
  return contentBlockText(value.content);
}

/** The text in a `{"result": "..."}` wrapper, or `null` when `value` is not one. */
function resultWrapperText(value: unknown): string | null {
  if (!isRecord(value) || typeof value.result !== "string") return null;
  return Object.keys(value).length === 1 ? value.result : null;
}

function parseJsonContainer(text: string): unknown {
  const trimmed = text.trim();
  if (!trimmed.startsWith("{") && !trimmed.startsWith("[")) return undefined;
  try {
    return JSON.parse(trimmed) as unknown;
  } catch {
    return undefined;
  }
}

/** Joined text of an MCP content-block array, or `null` when `value` is not one. */
export function contentBlockText(value: unknown): string | null {
  if (!Array.isArray(value) || value.length === 0) return null;
  const texts: string[] = [];
  for (const block of value) {
    if (!isRecord(block) || typeof block.type !== "string") return null;
    if (block.type === "text") {
      if (typeof block.text !== "string") return null;
      texts.push(block.text);
    }
  }
  return texts.length > 0 ? texts.join("\n\n") : null;
}

// Prefixes tools and MCP servers use for a failed call, e.g. "Error: 422 ...",
// "MCP error -32602: ...", "Error executing tool x: ...".
const ERROR_TEXT_RE = /^(?:(?:error|fatal)\s*:|mcp error\b|error (?:executing|calling|running)\b)/i;
const TOOL_USE_ERROR_RE = /^<tool_use_error>([\s\S]*?)(?:<\/tool_use_error>)?\s*$/;
// OpenCode and the runtime's executor adapter report a failed call as
// "[error] <message>". Case-sensitive: "[ERROR] ..." also starts build logs.
const BRACKETED_ERROR_RE = /^\[error\](?:\s+([\s\S]*))?$/;
const UNNAMED_ERROR = "The tool reported an error.";
// Text a harness writes in place of a tool's output when a permission check or the user
// refused the call: Claude Code's own, and claude-sdk's `PermissionResultDeny` defaults.
const PERMISSION_DENIAL_RE =
  /^(?:Permission for this tool use was denied\.|Permission to use [^\n]*?\bdenied\b[^\n]*|Claude requested permissions to use [^\n]*?, but you haven't granted it yet\.|The user doesn't want to (?:proceed with this tool use|take this action right now)\.|(?:Denied via Omnigent elicitation|Denied by Omnigent TOOL_CALL policy|Approval required by Omnigent TOOL_CALL policy)$|Unexpected Omnigent TOOL_CALL policy verdict: [^\n]*)/;

/** Native Claude permission results do not carry an `Error:` prefix. */
export function isToolPermissionDenial(message: string): boolean {
  return (
    message.startsWith(
      "Permission for this action was denied by the Claude Code auto mode classifier. Reason:",
    ) ||
    message.startsWith("Permission for this action has been denied. Reason:") ||
    message.startsWith("Permission for this tool use was denied.") ||
    /^Claude requested permissions to use \S+, but you haven't granted it yet\./.test(message)
  );
}

/** The failure message a tool reported in its output, or `null` when it succeeded. */
export function toolErrorMessage(parsed: ParsedToolOutput): string | null {
  if (parsed.kind === "json") {
    if (!isRecord(parsed.value)) return null;
    const { error, message, isError, content } = parsed.value;
    if (typeof error === "string" && error.length > 0) return error;
    if (isRecord(error)) return nonEmpty(error.message) ?? UNNAMED_ERROR;
    if (error === true) return nonEmpty(message) ?? UNNAMED_ERROR;
    // A `{"content": [...], "isError": true}` result, as SDK Pi stores its failures.
    if (isError === true) return nonEmpty(contentBlockText(content)?.trim()) ?? UNNAMED_ERROR;
    return null;
  }
  const text = stripAnsi(parsed.text).trim();
  const wrapped = TOOL_USE_ERROR_RE.exec(text);
  if (wrapped !== null) return nonEmpty(wrapped[1]!.trim()) ?? UNNAMED_ERROR;
  return ERROR_TEXT_RE.test(text) || isToolPermissionDenial(text) ? text : null;
}

/**
 * A file-edit tool's reported failure. Edit tools never echo arbitrary text, so
 * the "[error] <message>" form counts here but not for tools such as shells.
 */
export function editErrorMessage(output: string): string | null {
  const parsed = parseToolOutput(output);
  if (parsed.kind === "text") {
    const bracketed = BRACKETED_ERROR_RE.exec(stripAnsi(parsed.text).trim());
    if (bracketed !== null) return nonEmpty(bracketed[1]?.trim()) ?? UNNAMED_ERROR;
  }
  return toolErrorMessage(parsed);
}

/**
 * A failure the harness wrote in place of a tool's output: Claude's
 * `<tool_use_error>` wrapper or permission denial, or with `bracketed` the
 * "[error] <message>" form. Unlike {@link toolErrorMessage}, output merely
 * starting with "Error:" is not one.
 */
export function harnessErrorMessage(
  parsed: ParsedToolOutput,
  { bracketed }: { bracketed: boolean },
): string | null {
  if (parsed.kind !== "text") return null;
  const text = stripAnsi(parsed.text).trim();
  const denial = text.match(PERMISSION_DENIAL_RE);
  if (denial !== null) return denial[0];
  const match =
    text.match(TOOL_USE_ERROR_RE) ?? (bracketed ? text.match(BRACKETED_ERROR_RE) : null);
  if (match === null) return null;
  return nonEmpty(match[1]?.trim()) ?? UNNAMED_ERROR;
}

function nonEmpty(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

/** First non-blank line of a text, without ANSI escapes. */
export function firstLine(text: string): string {
  for (const line of stripAnsi(text).split("\n")) {
    const trimmed = line.trim();
    if (trimmed.length > 0) return trimmed;
  }
  return "";
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

// Field names that carry a record's display title, its supporting detail, and
// its lifecycle status, across the shapes MCP servers and harness tools return.
const TITLE_KEYS = [
  "title",
  "name",
  "label",
  "subject",
  "summary",
  "content",
  "step",
  "text",
  "message",
] as const;
const DETAIL_KEYS = ["description", "detail", "details", "body", "reason"] as const;
const STATUS_KEYS = ["status", "state"] as const;

const TITLE_MAX_CHARS = 200;

export interface PickedField {
  key: string;
  value: string;
}

/** The first of `keys` holding a non-blank string accepted by `accept`. */
function pickString(
  record: Record<string, unknown>,
  keys: readonly string[],
  accept: (value: string) => boolean = () => true,
): PickedField | null {
  for (const key of keys) {
    const value = record[key];
    if (typeof value !== "string") continue;
    const trimmed = value.trim();
    if (trimmed.length > 0 && accept(trimmed)) return { key, value: trimmed };
  }
  return null;
}

/** The single-line field that titles a record (`title`, `name`, ...), or `null`. */
export function pickTitleField(record: Record<string, unknown>): PickedField | null {
  // A multi-line `content` or `text` is a document body, not a title.
  return pickString(
    record,
    TITLE_KEYS,
    (value) => !value.includes("\n") && value.length <= TITLE_MAX_CHARS,
  );
}

/** The field with a record's supporting detail (`description`, ...), or `null`. */
export function pickDetailField(record: Record<string, unknown>): PickedField | null {
  return pickString(record, DETAIL_KEYS);
}

/** The field with a record's lifecycle status (`status`, `state`), or `null`. */
export function pickStatusField(record: Record<string, unknown>): PickedField | null {
  return pickString(record, STATUS_KEYS, (value) => value.length <= 40);
}

export type StatusTone = "success" | "active" | "failure" | "neutral";

const STATUS_TONES: Record<string, StatusTone> = {
  completed: "success",
  complete: "success",
  done: "success",
  success: "success",
  succeeded: "success",
  passed: "success",
  merged: "success",
  resolved: "success",
  "in-progress": "active",
  running: "active",
  active: "active",
  started: "active",
  failed: "failure",
  failure: "failure",
  error: "failure",
  errored: "failure",
  cancelled: "failure",
  canceled: "failure",
  blocked: "failure",
  rejected: "failure",
};

/** How a status value should be colored: "in_progress" -> "active". */
export function statusTone(status: string): StatusTone {
  const key = status
    .trim()
    .toLowerCase()
    .replace(/[\s_]+/g, "-");
  return ownValue(STATUS_TONES, key) ?? "neutral";
}

/** A status value as words: "in_progress" -> "in progress". */
export function statusLabel(status: string): string {
  return status.trim().replace(/[_-]+/g, " ");
}

const ISO_TIMESTAMP_RE =
  /^(\d{4})-(\d{2})-(\d{2})T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$/;

/** Epoch milliseconds of an ISO-8601 date-time string, or `null` for anything else. */
export function isoTimestampMs(text: string): number | null {
  const match = ISO_TIMESTAMP_RE.exec(text);
  if (match === null) return null;
  // Date.parse rolls an impossible date (February 30) into the next month.
  const [year, month, day] = match.slice(1, 4).map(Number) as [number, number, number];
  const calendar = new Date(Date.UTC(year, month - 1, day));
  if (calendar.getUTCMonth() !== month - 1 || calendar.getUTCDate() !== day) return null;
  const ms = Date.parse(text);
  return Number.isFinite(ms) ? ms : null;
}

// The only field names whose text renders as markdown (an issue description, a PR body).
const PROSE_KEY_WORDS = new Set(["body", "comment", "description", "note", "summary"]);
// Field names whose text is source, a command, output or data, which must keep its exact layout.
const CODE_KEY_WORDS = new Set([
  "cmd",
  "code",
  "command",
  "content",
  "contents",
  "diff",
  "html",
  "json",
  "log",
  "logs",
  "output",
  "patch",
  "pattern",
  "query",
  "regex",
  "script",
  "source",
  "sql",
  "stack",
  "stderr",
  "stdout",
  "str",
  "string",
  "traceback",
  "xml",
  "yaml",
]);

// JSON, XML or an HTML document, but not prose opening with `[link](url)` or `[1] See`.
function looksLikeData(text: string): boolean {
  const start = text.trimStart();
  if (/^(?:\{|<\?xml\b|<!DOCTYPE\b)/i.test(start)) return true;
  if (!start.startsWith("[")) return false;
  // `[{`, `["`, `[[` and `[]` open an array even when the text is cut off.
  if (/^\[\s*[[{"\]]/.test(start)) return true;
  try {
    JSON.parse(start);
    return true;
  } catch {
    return false;
  }
}

/** Whether a long string under `key` is prose to render as markdown rather than literal text. */
export function isProseText(text: string, key?: string): boolean {
  const keyWords = key === undefined ? [] : identifierWords(key);
  if (!keyWords.some((word) => hasKeyWord(PROSE_KEY_WORDS, word))) return false;
  if (keyWords.some((word) => hasKeyWord(CODE_KEY_WORDS, word))) return false;
  return !looksLikeData(text);
}

// A key word or its plural (`commands`, `patches`, `queries`) in `words`.
function hasKeyWord(words: ReadonlySet<string>, word: string): boolean {
  const singulars = [
    word,
    word.replace(/s$/, ""),
    word.replace(/es$/, ""),
    word.replace(/ies$/, "y"),
  ];
  return singulars.some((singular) => words.has(singular));
}
