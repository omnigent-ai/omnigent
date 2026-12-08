// Claude previews may end mid-JSON; recover only received command text and report truncation.

import type { ElicitationRequest } from "./events";
import type { ShellCommandApproval } from "./types";

export interface BashRequestField {
  name: string;
  /** The field's value as shown: a string as-is, anything else as JSON. */
  value: string;
}

export interface BashCommandSubject {
  /** The command text, with its line breaks decoded from the JSON string. */
  command: string;
  /** True when the preview ended before the command did. */
  commandTruncated: boolean;
  /** True when the preview ended early, so later request fields may be missing. */
  requestTruncated: boolean;
  /** The request's fields other than `command`, in order. */
  fields: BashRequestField[];
  /** True when the request turns the sandbox off for this command. */
  sandboxDisabled: boolean;
}

const BASH_CALL = /^Bash\(([\s\S]*)$/;
// The command's JSON string, up to its closing quote (group 2) or the end of a cut preview. A
// trailing lone backslash is left out, because it may be the start of an escape the cut removed.
const COMMAND_FIELD = /"command"\s*:\s*"((?:[^"\\]|\\[\s\S])*)("?)/;
const SANDBOX_OFF = /"dangerouslyDisableSandbox"\s*:\s*true/;
const SUMMARY_LIMIT = 80;

/** Decode the body of a JSON string that may be cut mid-escape; falls back to the raw text. */
function decodeJsonString(raw: string): string {
  try {
    return JSON.parse(`"${raw}"`) as string;
  } catch {
    // A cut `\uXXXX` escape: drop the incomplete tail and decode what is left.
    const complete = raw.replace(/\\u[0-9a-fA-F]{0,3}$/, "");
    try {
      return JSON.parse(`"${complete}"`) as string;
    } catch {
      return complete;
    }
  }
}

function fieldValue(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

/**
 * The command and other fields of a `Bash(...)` permission preview, or null when the preview is
 * not a Bash call with a JSON input.
 */
export function bashCommandOf(contentPreview: string): BashCommandSubject | null {
  const call = BASH_CALL.exec(contentPreview.trim());
  if (!call) return null;
  let body = call[1];
  if (body.endsWith(")")) body = body.slice(0, -1);
  if (!body.startsWith("{")) return null;
  try {
    const parsed: unknown = JSON.parse(body);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
    const { command, ...rest } = parsed as Record<string, unknown>;
    if (typeof command !== "string") return null;
    return {
      command,
      commandTruncated: false,
      requestTruncated: false,
      fields: Object.entries(rest).map(([name, value]) => ({ name, value: fieldValue(value) })),
      sandboxDisabled: rest.dangerouslyDisableSandbox === true,
    };
  } catch {
    // Not a whole JSON object: the preview was cut. Keep what the command field holds.
  }
  const field = COMMAND_FIELD.exec(body);
  return {
    command: field ? decodeJsonString(field[1]) : "",
    commandTruncated: field === null || field[2] !== '"',
    requestTruncated: true,
    fields: [],
    sandboxDisabled: SANDBOX_OFF.test(body),
  };
}

/** The command's first non-empty line, shortened for a one-line summary; `…` marks more lines. */
function firstLine(command: string): string {
  const lines = command.split("\n").filter((part) => part.trim() !== "");
  const text = (lines[0] ?? "").trim();
  const shortened = text.length > SUMMARY_LIMIT ? `${text.slice(0, SUMMARY_LIMIT - 1)}…` : text;
  return lines.length > 1 ? `${shortened} …` : shortened;
}

/** One-line label for a collapsed row, e.g. `Bash · git push origin release`. */
export function approvalActionSummary(elicitation: ElicitationRequest): string | null {
  if (elicitation.shellCommand) {
    const summary = firstLine(elicitation.shellCommand.command);
    return summary ? `Shell · ${summary}` : "Shell";
  }
  const shell = bashCommandOf(elicitation.contentPreview);
  if (shell === null) return null;
  const summary = firstLine(shell.command);
  return summary ? `Bash · ${summary}` : "Bash";
}

/** Longest agent-written purpose shown on a card, matching the server's cap. */
export const AGENT_PURPOSE_MAX_CHARS = 240;
const MAX_COMBINING_MARKS = 2;
// Format (bidi overrides, isolates, zero-width), private-use, surrogate and unassigned characters.
const DROPPED_CHARACTER = /[\p{Cf}\p{Co}\p{Cs}\p{Cn}]/u;
// Controls (newline, tab, ESC) and the Unicode line / paragraph separators.
const LINE_BREAKING_CHARACTER = /[\p{Cc}\p{Zl}\p{Zp}]/u;
const COMBINING_MARK = /[\p{Mn}\p{Me}]/u;

/**
 * Reduce agent-written text to one bounded line of plain text, so it can't fake a second line,
 * reorder its neighbours with bidi controls, or stack marks over the card. Mirrors the server's
 * `sanitize_agent_purpose`; kept here too so an older or third-party producer can't skip it.
 */
export function sanitizeAgentText(value: unknown): string | null {
  if (typeof value !== "string") return null;
  let kept = "";
  let combiningRun = 0;
  for (const char of value) {
    if (DROPPED_CHARACTER.test(char)) continue;
    if (LINE_BREAKING_CHARACTER.test(char)) {
      kept += " ";
      combiningRun = 0;
      continue;
    }
    if (COMBINING_MARK.test(char)) {
      combiningRun += 1;
      if (combiningRun > MAX_COMBINING_MARKS) continue;
    } else {
      combiningRun = 0;
    }
    kept += char;
  }
  let text = kept.split(/\s+/).filter(Boolean).join(" ");
  const chars = Array.from(text);
  if (chars.length > AGENT_PURPOSE_MAX_CHARS) {
    text = `${chars
      .slice(0, AGENT_PURPOSE_MAX_CHARS - 1)
      .join("")
      .trimEnd()}…`;
  }
  return text || null;
}

/** The `shell_command` extra of a policy approval prompt, or null when absent or malformed. */
export function shellCommandApprovalFromWire(raw: unknown): ShellCommandApproval | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  const { command, cwd } = record;
  if (typeof command !== "string" || !command) return null;
  const other = record.other_arguments;
  const otherArguments =
    other && typeof other === "object" && !Array.isArray(other)
      ? (other as Record<string, unknown>)
      : {};
  return {
    command,
    commandTruncated: record.command_truncated === true,
    purpose: sanitizeAgentText(record.purpose),
    cwd: typeof cwd === "string" && cwd ? cwd : null,
    fields: Object.entries(otherArguments).map(([name, value]) => ({
      name,
      value: fieldValue(value),
    })),
    sandboxDisabled: otherArguments.dangerouslyDisableSandbox === true,
  };
}

// Invisible, look-alike-space or direction-changing characters. A command's own newlines, tabs,
// CRLF line endings and ordinary spaces are left alone.
const HIDDEN_CHARACTER =
  /[\p{Cf}\p{Co}\p{Cs}\p{Cn}\p{Zl}\p{Zp}\u115F\u1160\u3164\uFFA0]|[^\P{Zs} ]|\r(?!\n)|[^\P{Cc}\n\t\r]/gu;

/**
 * Show each invisible, look-alike-space or direction-changing character as a visible `⟨U+202E⟩`
 * marker, so a command (or its cwd and arguments) can't reorder or hide part of itself.
 */
export function revealHiddenCharacters(command: string): { text: string; revealed: boolean } {
  let revealed = false;
  const text = command.replace(HIDDEN_CHARACTER, (char) => {
    revealed = true;
    const code = char.codePointAt(0)!.toString(16).toUpperCase().padStart(4, "0");
    return `⟨U+${code}⟩`;
  });
  return { text, revealed };
}
