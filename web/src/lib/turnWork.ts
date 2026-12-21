// "Show your work" for an assistant answer: the queries a turn ran (SQL, shell
// and code) and the data sources it read (files, tables, URLs, web searches),
// read from the turn's own tool calls. Only what a call's name, arguments and
// recorded output state is listed; nothing is inferred from query text.

import { stripAnsi } from "@/lib/ansi";
import type { RenderItem } from "@/lib/renderItems";
import { parseShellToolOutput } from "@/lib/shellToolOutput";
import {
  formatToolTitle,
  humanizeToolName,
  shellToolCall,
  splitToolName,
  stripOmnigentPrefix,
  toolCallCategory,
} from "@/lib/toolTitle";
import {
  type ParsedToolOutput,
  identifierWords,
  isRecord,
  ownValue,
  parseToolOutput,
  contentBlockText,
  contentEnvelopeText,
  editErrorMessage,
  harnessErrorMessage,
  toolErrorMessage,
} from "@/lib/toolValue";

export type ToolRenderItem = Extract<RenderItem, { kind: "tool" | "native_tool" }>;
type ToolCallItem = Extract<RenderItem, { kind: "tool" }>;
type NativeToolItem = Extract<RenderItem, { kind: "native_tool" }>;

export type TurnQueryLanguage = "sql" | "shell" | "python" | "code";

/** `completed` means the call finished without reporting a failure. */
export type TurnCallStatus = "completed" | "failed" | "running" | "cancelled" | "no-output";

export interface TurnQuery {
  /** Stable key for the call within the turn. */
  key: string;
  item: ToolRenderItem;
  /** The tool's action label ("Execute SQL", "Shell command"). */
  label: string;
  /** Raw tool name as the call carries it. */
  toolName: string;
  /** MCP server that owns the tool, when another server's tool ran it. */
  server?: string;
  language: TurnQueryLanguage;
  /** The query, command or code to show; a shell command without Codex's login-shell wrapper. */
  text: string;
  /** The query, command or code exactly as the call passed it, for copying. */
  copyText: string;
  /** Data source the call's arguments name (`main.sales.orders`), or `null`. */
  dataSource: string | null;
  /** `null` when the record does not say (provider-managed calls without a status). */
  status: TurnCallStatus | null;
  error: string | null;
  durationS?: number;
  /** "12 rows" or "3 lines", from the recorded output; `null` without one. */
  resultSize: string | null;
}

export type TurnSourceKind = "file" | "table" | "url" | "web_search";

export interface TurnSource {
  key: string;
  kind: TurnSourceKind;
  /** Path, table name, URL or search text. */
  value: string;
  /** The MCP server whose table this is; a table's name alone is unique only on its server. */
  server?: string;
  /** Calls that used this source, in turn order. */
  items: ToolRenderItem[];
}

export interface TurnWork {
  queries: TurnQuery[];
  sources: TurnSource[];
}

type SourceRef = Pick<TurnSource, "kind" | "value" | "server">;

/** A query a call ran, read from its name and arguments alone. */
interface QueryCall {
  label: string;
  server?: string;
  language: TurnQueryLanguage;
  text: string;
  /** The recorded text when {@link text} is normalized for display. */
  copyText?: string;
  outputFormat?: Parameters<typeof parseShellToolOutput>[1];
}

/**
 * Whether a turn has calls to show behind its "Sources" button. Reads names and
 * arguments only, so it stays cheap on every render; a source whose call then
 * turns out to have failed is dropped by {@link collectTurnWork}.
 */
export function hasTurnWork(items: readonly RenderItem[]): boolean {
  return items.some((item) => {
    if (item.kind === "native_tool") {
      return nativeQueryCall(item) !== null || nativeWebSources(item).length > 0;
    }
    if (item.kind !== "tool") return false;
    const { name, arguments: args } = item.execution;
    const query = queryCall(name, args);
    if (query !== null) return true;
    return item.state === "output-available" && sourceRefs(name, args, null).length > 0;
  });
}

/** The queries and data sources of a turn's tool calls, in the order they ran. */
export function collectTurnWork(items: readonly RenderItem[]): TurnWork {
  const queries: TurnQuery[] = [];
  const sources = new Map<string, TurnSource>();
  const addSources = (refs: SourceRef[], item: ToolRenderItem) => {
    for (const ref of refs) {
      const key = JSON.stringify([ref.kind, ref.server ?? null, ref.value]);
      const existing = sources.get(key);
      if (existing === undefined) sources.set(key, { key, ...ref, items: [item] });
      else if (!existing.items.includes(item)) existing.items.push(item);
    }
  };

  items.forEach((item, index) => {
    if (item.kind === "tool") {
      const { name, arguments: args, callId } = item.execution;
      const call = queryCall(name, args);
      const query = call === null ? null : toolQuery(item, `${index}:${callId}`, call);
      // Only a call that finished without a reported failure read its sources.
      const read = query === null ? completedWithoutFailure(item) : query.status === "completed";
      if (query !== null) queries.push(query);
      if (read) addSources(sourceRefs(name, args, call), item);
      return;
    }
    if (item.kind === "native_tool") {
      const call = nativeQueryCall(item);
      if (call !== null) queries.push(nativeQuery(item, `${index}:${item.itemId ?? ""}`, call));
      addSources(nativeWebSources(item), item);
    }
  });

  return { queries, sources: [...sources.values()] };
}

function queryCall(name: string, args: Record<string, unknown>): QueryCall | null {
  const { server, tool } = splitToolName(name);
  const owner = server === undefined ? {} : { server };
  const shell = shellToolCall(name, args);
  if (shell !== null) {
    return {
      label: "Shell command",
      language: "shell",
      text: shell.command,
      copyText: typeof args.command === "string" ? args.command : shell.command,
      outputFormat: shell.outputFormat,
      ...owner,
    };
  }
  const label = humanizeToolName(tool, server);
  const sql = sqlArgument(tool, args);
  if (sql !== null) return { label, language: "sql", text: sql, ...owner };
  const code = codeArgument(tool, args);
  return code === null ? null : { label, ...code, ...owner };
}

function toolQuery(item: ToolCallItem, key: string, call: QueryCall): TurnQuery {
  const base = {
    key,
    item,
    toolName: item.execution.name,
    label: call.label,
    language: call.language,
    text: call.text,
    copyText: call.copyText ?? call.text,
    ...(call.server === undefined ? {} : { server: call.server }),
    durationS: item.duration,
    dataSource: argumentDataSource(item.execution.arguments),
  };
  if (item.output === null) return { ...base, ...callStatus(item.state, null), resultSize: null };

  if (call.outputFormat !== undefined) {
    const recorded = readResult(item.output);
    const parsed = parseShellToolOutput(recorded.text, call.outputFormat);
    // A shell's own output may say anything; only its exit status or a harness flag is a failure.
    // Claude's `<tool_use_error>` and OpenCode's `[error] ...` replace the output entirely.
    let failure =
      recorded.flagged ??
      harnessErrorMessage(parseToolOutput(item.output), {
        // OpenCode's `bash` writes "[error] ..."; pi-native's `bash` shares the name, so a
        // command it ran that prints exactly that is read as failed. Claude's `Bash` never is.
        bracketed: stripOmnigentPrefix(item.execution.name) === "bash",
      }) ??
      sysOsShellRefusal(recorded.text, call.outputFormat) ??
      flaggedFailure(item, recorded.text);
    if (parsed.timedOut) failure = "Timed out";
    else if (parsed.exitCode !== null && parsed.exitCode !== 0) failure = `Exit ${parsed.exitCode}`;
    const status = callStatus(item.state, failure);
    return { ...base, ...status, resultSize: sizeUnlessFailed(status, lineCount(parsed.text)) };
  }

  const { text, parsed, failure } = readResult(item.output);
  const flagged = flaggedFailure(item, text);
  const statement = call.language === "sql" && flagged === null ? statementState(parsed) : null;
  const status =
    statement !== null && item.state === "output-available"
      ? statement
      : callStatus(item.state, flagged ?? failure);
  const size = call.language === "sql" ? sqlResultSize(parsed) : lineCount(parsed.text);
  return { ...base, ...status, resultSize: sizeUnlessFailed(status, size) };
}

/** `sys_os_shell`'s own error when it ran no command: an `error` and neither output stream. */
function sysOsShellRefusal(text: string, format: QueryCall["outputFormat"]): string | null {
  if (format !== "sys-os-json") return null;
  const parsed = parseToolOutput(text);
  if (parsed.kind !== "json" || !isRecord(parsed.value)) return null;
  const { stdout, stderr, error } = parsed.value;
  if (typeof stdout === "string" || typeof stderr === "string") return null;
  return typeof error === "string" && error.length > 0 ? error : null;
}

/** The output as a failure when the harness flagged the call failed or refused (`is_error`). */
function flaggedFailure(item: ToolCallItem, text: string): string | null {
  if (item.outputIsError !== true) return null;
  return stripAnsi(text).trim() || "The tool reported an error.";
}

function sizeUnlessFailed(status: { status: TurnCallStatus }, size: string): string | null {
  return status.status === "completed" ? size : null;
}

function completedWithoutFailure(item: ToolCallItem): boolean {
  if (item.state !== "output-available" || item.outputIsError === true) return false;
  if (item.output === null) return true;
  const { name, arguments: args } = item.execution;
  // A native read's output is the file's text; `sys_os_read` returns a JSON result record.
  const fileText =
    toolCallCategory({ name, args }) === "read" && stripOmnigentPrefix(name) !== "sys_os_read";
  const result = readResult(item.output, { fileText });
  if (result.failure !== null) return false;
  // A statement API's failed, cancelled or pending state, for SQL too plain to list.
  return statementArguments(args).length === 0 || statementState(result.parsed) === null;
}

interface RecordedResult {
  /** The tool's own output text, out of any Pi envelope, MCP content array or result wrapper. */
  text: string;
  parsed: ParsedToolOutput;
  /** The reported failure, or `null` when the result reports none. */
  failure: string | null;
  /** A failure the harness flagged on its envelope (`"isError": true`), whatever the output says. */
  flagged: string | null;
}

/**
 * A recorded result, unwrapped from Pi's `{"content": [...], "isError": false}`
 * envelope. Unwrapped text is the tool's own output, so only a JSON error record
 * in it counts as a failure; otherwise OpenCode's `[error] ...`, a harness's
 * permission denial and the other recorded failure shapes do. With `fileText`
 * the output is a file's contents, so JSON in it is never an error record.
 */
function readResult(output: string, { fileText = false } = {}): RecordedResult {
  const outer = parseToolOutput(output);
  // `parseToolOutput` already unwrapped an MCP content-block array; don't peel twice.
  const record =
    outer.kind === "json" && outer.text === output && isRecord(outer.value) ? outer.value : null;
  // Pi's failure envelope: content blocks plus `isError`, not merely a record saying so.
  const flaggedText = record?.isError === true ? contentBlockText(record.content) : null;
  if (flaggedText !== null) {
    const failure = editErrorMessage(output);
    return {
      text: flaggedText,
      parsed: outer,
      failure,
      flagged: failure,
    };
  }
  const envelope = record === null ? null : contentEnvelopeText(record);
  if (envelope === null) {
    // Unwrapped text, so a shell parser sees the structured result inside an MCP array.
    // A file's text may open with "Error:" or hold JSON; only a harness's marker is a failure.
    const failure = fileText
      ? harnessErrorMessage(outer, { bracketed: true })
      : (harnessErrorMessage(outer, { bracketed: false }) ?? editErrorMessage(output));
    return { text: outer.text, parsed: outer, failure, flagged: null };
  }
  const inner = parseToolOutput(envelope);
  return {
    text: envelope,
    parsed: inner,
    failure: !fileText && inner.kind === "json" ? toolErrorMessage(inner) : null,
    flagged: null,
  };
}

function callStatus(
  state: ToolCallItem["state"],
  failure: string | null,
): { status: TurnCallStatus; error: string | null } {
  switch (state) {
    case "input-available":
      return { status: "running", error: null };
    case "cancelled":
      return { status: "cancelled", error: null };
    case "no-output":
      return { status: "no-output", error: null };
    case "output-error":
      return { status: "failed", error: failure };
    case "output-available":
      return failure === null
        ? { status: "completed", error: null }
        : { status: "failed", error: failure };
  }
}

/**
 * A statement API's own outcome (`{"status": {"state": "FAILED", "error": ...}}`,
 * as Databricks reports it), or `null` when the output reports none.
 */
function statementState(
  parsed: ParsedToolOutput,
): { status: TurnCallStatus; error: string | null } | null {
  if (parsed.kind !== "json" || !isRecord(parsed.value)) return null;
  const status = parsed.value.status;
  if (!isRecord(status) || typeof status.state !== "string") return null;
  switch (status.state.toUpperCase()) {
    case "FAILED": {
      const error = isRecord(status.error) ? status.error.message : undefined;
      return {
        status: "failed",
        error: typeof error === "string" && error !== "" ? error : "The statement failed.",
      };
    }
    case "CANCELED":
    case "CANCELLED":
      return { status: "cancelled", error: null };
    case "PENDING":
    case "RUNNING":
      return { status: "running", error: null };
    default:
      return null;
  }
}

// Argument keys that hold SQL by name: `sql`, `sql_query`, `sqlText`.
const SQL_KEY_SUFFIXES = new Set(["query", "text", "statement", "string", "command"]);
// Keys that hold SQL only when the tool runs queries and the text reads as SQL.
const QUERY_KEY_WORDS = new Set(["query", "statement"]);
const QUERY_TOOL_WORDS = new Set(["query", "statement"]);
// Keys whose SQL-reading value is a statement the call ran (`query_text`, `stmt`).
const STATEMENT_KEY_WORDS = new Set(["query", "statement", "stmt"]);
// Tools that take SQL or code without running it, in verb and noun form (`sql_formatter`).
const NON_EXECUTING_TOOL_WORDS = new Set([
  "lint",
  "linter",
  "format",
  "formatter",
  "validate",
  "validator",
  "parse",
  "parser",
  "translate",
  "translator",
  "convert",
  "converter",
  "transpile",
  "transpiler",
  "generate",
  "generator",
]);
// Statement openings, strict enough that "Show me the top customers" is not SQL.
const SQL_START_RE =
  /^(?:with\s+\w+(?:\s*\([^)]*\))?\s+as\s*\(|select\s[\s\S]*\bfrom\s|select\s+[\d'"*(@-]|show\s+(?:tables|views|databases|schemas|catalogs|columns|functions|grants|partitions|create|tblproperties)\b|(?:describe|desc)\s+(?:table|extended|formatted|detail|history|schema|database|catalog|function|[\w`"]+\.[\w`"]+)|explain\s+(?:select|with|insert|update|delete|analyze|extended|formatted|cost)\b|insert\s+(?:into|overwrite)\s|(?:replace|upsert)\s+into\s+[\w.`"]+\s*(?:\(|values\b|select\b|set\b)|truncate\s+(?:table\s+(?:if\s+exists\s+)?(?:\w+|`[^`\n]*`|"[^"\n]*")(?:\.(?:\w+|`[^`\n]*`|"[^"\n]*"))*\s*(?:;|$|partition\b|\()|(?:(?:\w+|`[^`\n]*`|"[^"\n]*")(?:\.(?:\w+|`[^`\n]*`|"[^"\n]*"))+|(?:`[^`\n]*`|"[^"\n]*"))\s*(?:;|$)|\w+\s*;\s*$)|update\s+\S+\s+set\s|delete\s+from\s|merge\s+into\s|create\s+(?:or\s+replace\s+)?(?:temp\s+|temporary\s+)?(?:table|view|schema|database|index|function)\b|alter\s+(?:table|view|schema)\s|drop\s+(?:table|view|schema|database|index)\b|pragma\s|values\s*\()/i;
// Operators, function calls, qualified names or clauses prose rarely has; commas
// and spaced parentheses are ordinary punctuation ("from EMEA (last month)").
const SQL_STRUCTURE_RE =
  /[*;=<>]|\w\(|\b[A-Za-z_]\w*\.[A-Za-z_]\w+|\b(?:group\s+by|order\s+by|limit\s+\d|join\s+\S+\s+(?:\w+\s+)?(?:on|using)\b|union\s+(?:all\s+)?select\b)|^select\s+[\w.]+(?:\s*,\s*[\w.]+)+\s+from\s+[\w.`"]+\s*(?:;|$|\b(?:where|group|order|limit|join|as)\b)/i;
const SQL_KEYWORD_START_RE =
  /^(?:select|with|insert|update|delete|merge|create|alter|drop|truncate|pragma|values|call|use|set|explain|describe|desc|show|grant|revoke|copy|optimize|vacuum|analyze|refresh|cache|uncache|msck)\b/i;
const READ_ONLY_SQL_RE = /^(?:select|with|show|describe|desc|explain|values)\b/i;
// Anywhere in a statement, marks it as possibly writing (`WITH x AS (...) INSERT INTO t`).
const SQL_WRITE_WORD_RE =
  /\b(?:insert|upsert|update|delete|merge|into|create|drop|alter|truncate|copy|grant|revoke|vacuum|optimize|refresh)\b|\breplace\s+(?:into|table|view)\b/i;
// String literals, quoted identifiers and comments, which may name write words harmlessly.
const SQL_QUOTED_OR_COMMENT_RE = /'(?:[^']|'')*'|"(?:[^"]|"")*"|`[^`]*`|--[^\n]*|\/\*[\s\S]*?\*\//g;
const LEADING_SQL_COMMENTS_RE = /^(?:\s+|--[^\n]*(?:\n|$)|\/\*[\s\S]*?\*\/)*/;

function sqlArgument(tool: string, args: Record<string, unknown>): string | null {
  const toolWords = identifierWords(tool);
  if (toolWords.some((word) => NON_EXECUTING_TOOL_WORDS.has(word))) return null;
  // `save_query` keeps SQL without running it; `write_query` and `explain_query` run theirs.
  if (handlesWithoutRunning(toolWords, SQL_HANDLING_WORDS)) return null;
  // `text_to_sql` and `sql_to_python` convert SQL; `run_sql_to_csv` still runs it.
  const sqlIndex = toolWords.indexOf("sql");
  const converts =
    [toolWords[sqlIndex - 1], toolWords[sqlIndex + 1]].some(
      (word) => word === "to" || word === "2",
    ) && !toolWords.some((word) => CODE_RUN_WORDS.has(word));
  if (sqlIndex >= 0 && converts) return null;
  const sqlTool = sqlIndex >= 0;
  const queryTool = toolWords.some((word) => QUERY_TOOL_WORDS.has(word));
  for (const [key, value] of Object.entries(args)) {
    if (typeof value !== "string" || value.trim() === "") continue;
    const keyWords = identifierWords(key);
    if (isSqlKey(keyWords)) return value;
    if (!isQueryKey(keyWords)) continue;
    // A SQL tool's statement needs no FROM (`SELECT current_catalog()`), only a
    // keyword and SQL punctuation; a generic query tool's text must read fully as SQL.
    if (sqlTool && readsAsSql(value)) return value;
    if (queryTool && looksLikeSql(value) && SQL_STRUCTURE_RE.test(value)) return value;
  }
  return null;
}

/** `sql`, `sql_query`, `sqlText`: a key that holds SQL by its name. */
function isSqlKey(keyWords: readonly string[]): boolean {
  const [first, second, ...rest] = keyWords;
  return (
    first === "sql" && rest.length === 0 && (second === undefined || SQL_KEY_SUFFIXES.has(second))
  );
}

function isQueryKey(keyWords: readonly string[]): boolean {
  const last = keyWords.at(-1);
  return last !== undefined && QUERY_KEY_WORDS.has(last);
}

/** A statement opening, or a SQL keyword followed by SQL punctuation. */
function readsAsSql(value: string): boolean {
  const statement = withoutLeadingComments(value);
  return (
    looksLikeSql(value) ||
    (SQL_KEYWORD_START_RE.test(statement) && SQL_STRUCTURE_RE.test(statement))
  );
}

/**
 * Every statement a call's arguments hold, though too plain to list as SQL
 * (`DELETE FROM orders`): a SQL-named value, or a query value that reads as SQL.
 */
function statementArguments(args: Record<string, unknown>): string[] {
  return Object.entries(args).flatMap(([key, value]) => {
    if (typeof value !== "string" || value.trim() === "") return [];
    const keyWords = identifierWords(key);
    if (isSqlKey(keyWords)) return [value];
    const queryKey = keyWords.some((word) => STATEMENT_KEY_WORDS.has(word));
    return queryKey && readsAsSql(value) ? [value] : [];
  });
}

/** Conservatively read-only: a read opening and no write keyword anywhere. */
function isReadOnlySql(text: string): boolean {
  const code = text.replace(SQL_QUOTED_OR_COMMENT_RE, " ").trim();
  // `SHOW CREATE TABLE t` reads a definition.
  const scanned = code.replace(/^show\s+create\b/i, "show");
  return READ_ONLY_SQL_RE.test(code) && !SQL_WRITE_WORD_RE.test(scanned);
}

function withoutLeadingComments(text: string): string {
  return text.replace(LEADING_SQL_COMMENTS_RE, "");
}

/** Whether `text` opens with a SQL statement, after any leading comments. */
export function looksLikeSql(text: string): boolean {
  return SQL_START_RE.test(withoutLeadingComments(text));
}

// Tool-name words that mark a `code` argument as code the tool runs.
const CODE_RUNTIME_WORDS = new Set([
  "python",
  "ipython",
  "jupyter",
  "notebook",
  "interpreter",
  "repl",
]);
const CODE_RUN_WORDS = new Set(["exec", "execute", "run", "eval"]);
// Tool-name words for handling code without running it, unless a run word says otherwise.
const CODE_HANDLING_WORDS = new Set([
  ...NON_EXECUTING_TOOL_WORDS,
  "analyze",
  "check",
  "create",
  "edit",
  "explain",
  "review",
  "save",
  "update",
  "write",
]);
// SQL tools named `write_query` or `explain_query` still run their statement.
const SQL_HANDLING_WORDS = new Set(["save"]);
const PYTHON_TOOL_WORDS = new Set(["python", "ipython", "jupyter", "notebook"]);

/** Whether a tool's name says it handles code or SQL without running it. */
function handlesWithoutRunning(
  toolWords: readonly string[],
  handlingWords: ReadonlySet<string>,
): boolean {
  return (
    !toolWords.some((word) => CODE_RUN_WORDS.has(word)) &&
    toolWords.some((word) => handlingWords.has(word))
  );
}

function codeArgument(
  tool: string,
  args: Record<string, unknown>,
): { text: string; language: TurnQueryLanguage } | null {
  const code = args.code;
  if (typeof code !== "string" || code.trim() === "") return null;
  const words = identifierWords(tool);
  const namesRun = words.some((word) => CODE_RUN_WORDS.has(word));
  // `lint_python` inspects code; `generate_and_run_code` still runs it.
  if (handlesWithoutRunning(words, CODE_HANDLING_WORDS)) return null;
  const runsCode =
    words.some((word) => CODE_RUNTIME_WORDS.has(word)) || (words.includes("code") && namesRun);
  if (!runsCode) return null;
  const declared = typeof args.language === "string" ? args.language.toLowerCase() : null;
  const python =
    declared === "python" ||
    (declared === null && words.some((word) => PYTHON_TOOL_WORDS.has(word)));
  return { text: code, language: python ? "python" : "code" };
}

// Argument keys naming where a query reads from, outermost first.
const CATALOG_KEYS = ["catalog", "catalog_name"];
const SCHEMA_KEYS = ["schema", "schema_name", "database", "database_name", "dataset", "db"];
const TABLE_KEYS = ["table", "table_name", "full_table_name", "table_full_name"];
const WAREHOUSE_KEYS = ["warehouse_id", "warehouse"];

function firstString(args: Record<string, unknown>, keys: readonly string[]): string | null {
  for (const key of keys) {
    const value = ownValue(args, key);
    if (typeof value === "string" && value.trim() !== "") return value.trim();
  }
  return null;
}

/** The table the arguments name, qualified by any catalog and schema they also name. */
function argumentTable(args: Record<string, unknown>): string | null {
  const table = firstString(args, TABLE_KEYS);
  if (table === null) return null;
  if (table.includes(".")) return table;
  return [firstString(args, CATALOG_KEYS), firstString(args, SCHEMA_KEYS), table]
    .filter((part) => part !== null)
    .join(".");
}

/** Where the arguments say a query runs: a table, a schema, or a warehouse. */
function argumentDataSource(args: Record<string, unknown>): string | null {
  const warehouse = firstString(args, WAREHOUSE_KEYS);
  const scope =
    argumentTable(args) ??
    ([firstString(args, CATALOG_KEYS), firstString(args, SCHEMA_KEYS)]
      .filter((part) => part !== null)
      .join(".") ||
      null);
  if (scope !== null && warehouse !== null) return `${scope} (warehouse ${warehouse})`;
  if (warehouse !== null) return `warehouse ${warehouse}`;
  return scope;
}

// Web search and fetch tools across harnesses (Claude, Omnigent, OpenCode).
const WEB_SEARCH_TOOLS = new Set(["WebSearch", "web_search", "websearch"]);
const WEB_FETCH_TOOLS = new Set(["WebFetch", "web_fetch", "webfetch", "web_read"]);
const URL_KEYS = ["url", "uri"];
// Tool-name words for calls that change or send something; their table and
// URL arguments are targets, not sources.
const WRITE_TOOL_WORDS = new Set([
  "add",
  "alter",
  "approve",
  "archive",
  "assign",
  "attach",
  "close",
  "create",
  "delete",
  "drop",
  "edit",
  "detach",
  "insert",
  "merge",
  "patch",
  "post",
  "publish",
  "push",
  "put",
  "register",
  "remove",
  "rename",
  "replace",
  "save",
  "send",
  "set",
  "share",
  "submit",
  "subscribe",
  "truncate",
  "update",
  "upload",
  "upsert",
  "write",
]);

// Tool-name words for calls that read what their arguments name.
const READ_TOOL_WORDS = new Set([
  "browse",
  "crawl",
  "crawling",
  "describe",
  "download",
  "extract",
  "fetch",
  "get",
  "goto",
  "inspect",
  "list",
  "lookup",
  "navigate",
  "preview",
  "query",
  "read",
  "retrieve",
  "sample",
  "scrape",
  "search",
  "select",
  "show",
  "view",
  "visit",
]);
// Arguments that pick what a multi-purpose tool does (`action: "remove"`).
const ACTION_KEYS = ["action", "method", "operation", "op"];
const READ_ACTIONS = new Set([
  "browse",
  "crawl",
  "describe",
  "extract",
  "fetch",
  "get",
  "head",
  "list",
  "navigate",
  "options",
  "query",
  "read",
  "scrape",
  "search",
  "show",
  "view",
]);

function actionValues(args: Record<string, unknown>): unknown[] {
  return ACTION_KEYS.map((key) => ownValue(args, key)).filter(
    (action) => action !== undefined && action !== null,
  );
}

/**
 * Whether a write word in a call's name or a non-read action
 * (`sys_session_link_pr` with `action: "remove"`) makes its named targets what it writes.
 */
function writesItsTargets(name: string, args: Record<string, unknown>): boolean {
  const words = identifierWords(splitToolName(name).tool);
  if (words.some((word) => WRITE_TOOL_WORDS.has(word))) return true;
  return !actionValues(args).every(
    (action) => typeof action === "string" && READ_ACTIONS.has(action.trim().toLowerCase()),
  );
}

/** Whether a call's name says it reads what its arguments name, and nothing says it writes. */
function readsItsTargets(name: string, args: Record<string, unknown>): boolean {
  if (writesItsTargets(name, args)) return false;
  // OpenCode's `webfetch` is one word; `http_request` with `method: "GET"` reads too.
  return (
    WEB_FETCH_TOOLS.has(stripOmnigentPrefix(name)) ||
    identifierWords(splitToolName(name).tool).some((word) => READ_TOOL_WORDS.has(word)) ||
    actionValues(args).length > 0
  );
}

/** The sources a call's name and arguments say it read. */
function sourceRefs(
  name: string,
  args: Record<string, unknown>,
  query: QueryCall | null,
): SourceRef[] {
  const bare = stripOmnigentPrefix(name);
  // A shell `cat` is a command the queries list already shows, not a file read.
  if (query?.language === "shell") return [];
  const out: SourceRef[] = [];
  if (query === null && (toolCallCategory({ name, args }) === "read" || bare === "view_image")) {
    const path = formatToolTitle(name, args).filePath;
    if (path !== undefined) out.push({ kind: "file", value: path });
  }
  const reads = query === null && readsItsTargets(name, args);
  // A read-only SQL body still leaves `create_table`'s `table` a write target, and
  // a statement too plain to list as SQL (`DELETE FROM orders`) still writes it.
  const statements = [
    ...(query?.language === "sql" ? [query.text] : []),
    ...statementArguments(args),
  ];
  const readsTable =
    (query === null ? reads : query.language === "sql" && !writesItsTargets(name, args)) &&
    statements.every(isReadOnlySql);
  const table = readsTable ? argumentTable(args) : null;
  // Same-named tables on two MCP servers may be different databases' tables.
  const { server } = splitToolName(name);
  if (table !== null) {
    out.push({ kind: "table", value: table, ...(server === undefined ? {} : { server }) });
  }
  if (reads) {
    for (const key of URL_KEYS) {
      const url = webUrl(ownValue(args, key));
      if (url !== null) out.push({ kind: "url", value: url });
    }
  }
  if (WEB_SEARCH_TOOLS.has(bare) && typeof args.query === "string" && args.query.trim() !== "") {
    out.push({ kind: "web_search", value: args.query.trim() });
  }
  return out;
}

/** An http(s) URL as written, or `null` for anything else. */
export function webUrl(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  try {
    const url = new URL(text);
    return url.protocol === "http:" || url.protocol === "https:" ? text : null;
  } catch {
    return null;
  }
}

function nativeQueryCall(item: NativeToolItem): string | null {
  if (item.toolType !== "code_interpreter_call") return null;
  const code = item.data.code;
  return typeof code === "string" && code.trim() !== "" ? code : null;
}

function nativeQuery(item: NativeToolItem, key: string, code: string): TurnQuery {
  const status = item.data.status;
  return {
    key,
    item,
    label: item.label,
    toolName: item.toolType,
    // The provider's code interpreter runs Python.
    language: "python",
    text: code,
    copyText: code,
    dataSource: null,
    status: status === "completed" ? "completed" : status === "failed" ? "failed" : null,
    error: null,
    resultSize: null,
  };
}

/** A provider web call's search or opened page; `action.type` is "search" or "open_page". */
function nativeWebSources(item: NativeToolItem): SourceRef[] {
  if (item.toolType !== "web_search_call") return [];
  // A call that reports any outcome but completion read nothing; older records carry none.
  const status = item.data.status;
  if (typeof status === "string" && status !== "completed") return [];
  const action = item.data.action;
  if (!isRecord(action)) return [];
  if (action.type === "open_page") {
    const url = webUrl(action.url);
    return url === null ? [] : [{ kind: "url", value: url }];
  }
  // A search records one `query`, a `queries` list, or both.
  const queries = [action.query, ...(Array.isArray(action.queries) ? action.queries : [])];
  const texts = new Set<string>();
  for (const query of queries) {
    if (typeof query === "string" && query.trim() !== "") texts.add(query.trim());
  }
  return [...texts].map((value) => ({ kind: "web_search", value }));
}

// Fields a query result reports its rows in, at the top level or under `manifest`/`result`.
// A total counts the whole result; any other count may be one page of it.
const TOTAL_ROW_COUNT_KEYS = ["total_row_count", "totalRowCount", "total_rows", "totalRows"];
const PAGE_ROW_COUNT_KEYS = ["row_count", "rowCount", "num_rows", "rows_returned"];
const ROW_ARRAY_KEYS = ["rows", "data_array", "records", "results", "data"];
// Markers that the rows returned are one page of a longer result.
const MORE_ROWS_KEYS = ["next_page_token", "nextPageToken", "pageToken", "next_chunk_index"];
const ENVELOPE_KEYS = ["manifest", "result"];

interface RowCount {
  count: number;
  /** The rows are a page, or were cut short; the full result has more. */
  partial: boolean;
}

function isRowArray(value: unknown): value is unknown[] {
  return Array.isArray(value) && value.every((row) => isRecord(row) || Array.isArray(row));
}

function hasMoreRows(record: Record<string, unknown>): boolean {
  if (record.has_more === true || record.hasMore === true) return true;
  return MORE_ROWS_KEYS.some((key) => {
    const value = ownValue(record, key);
    return (typeof value === "string" && value !== "") || typeof value === "number";
  });
}

/** A non-negative integer count, also as a digit string (BigQuery's `totalRows`). */
function countField(record: Record<string, unknown>, keys: readonly string[]): number | null {
  for (const key of keys) {
    const count = ownValue(record, key);
    if (typeof count === "number" && Number.isInteger(count) && count >= 0) return count;
    if (typeof count === "string" && /^\d+$/.test(count)) return Number(count);
  }
  return null;
}

/**
 * Rows a query result reports. The record and its `manifest`/`result` envelopes
 * are read together, so a marker on any of them applies to a count on another.
 * A total stays exact across pages, but not when the result was truncated.
 */
function rowCount(value: unknown): RowCount | null {
  if (isRowArray(value)) return { count: value.length, partial: false };
  if (!isRecord(value)) return null;
  const records = [value];
  const envelopeArrays: unknown[][] = [];
  for (const key of ENVELOPE_KEYS) {
    const envelope = ownValue(value, key);
    if (isRecord(envelope)) records.push(envelope);
    else if (isRowArray(envelope)) envelopeArrays.push(envelope);
  }
  const truncated = records.some((record) => record.truncated === true);
  const partial = truncated || records.some(hasMoreRows);
  for (const record of records) {
    const total = countField(record, TOTAL_ROW_COUNT_KEYS);
    if (total !== null) return { count: total, partial: truncated };
  }
  for (const record of records) {
    const count = countField(record, PAGE_ROW_COUNT_KEYS);
    if (count !== null) return { count, partial };
  }
  for (const record of records) {
    for (const key of ROW_ARRAY_KEYS) {
      const rows = ownValue(record, key);
      if (isRowArray(rows)) return { count: rows.length, partial };
    }
  }
  const [rows] = envelopeArrays;
  return rows === undefined ? null : { count: rows.length, partial };
}

function sqlResultSize(parsed: ParsedToolOutput): string {
  const rows = parsed.kind === "json" ? rowCount(parsed.value) : null;
  if (rows === null) return lineCount(parsed.text);
  const unit = rows.count === 1 && !rows.partial ? "row" : "rows";
  return `${rows.count.toLocaleString()}${rows.partial ? "+" : ""} ${unit}`;
}

// The marker Omnigent appends to an output it capped (`omnigent/runtime/tool_output.py`).
const OMNIGENT_TRUNCATION_RE = /\n\n\[output truncated by omnigent: \d+ of \d+ bytes omitted\]\s*$/;

function lineCount(text: string): string {
  // The cap cuts any JSON wrapper too, so the kept text's lines say little of the output's.
  if (OMNIGENT_TRUNCATION_RE.test(text)) return "Truncated";
  const trimmed = text.replace(/\n+$/, "");
  if (trimmed.trim() === "") return "No output";
  const lines = trimmed.split("\n").length;
  return `${lines.toLocaleString()} ${lines === 1 ? "line" : "lines"}`;
}
