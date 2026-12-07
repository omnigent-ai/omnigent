// What a pending shell approval asks to run, read from the elicitation's `content_preview`.
//
// Claude's permission hook sends `Bash(<JSON of tool_input>)` as the preview, and the server cuts
// that JSON at its own cap. A complete preview parses, so the command keeps its real line breaks.
// A cut preview is rebuilt from the text that arrived, and the caller is told it was cut.

import type { ElicitationRequest } from "./events";

export interface BashCommandSubject {
  /** The command text, with its line breaks decoded from the JSON string. */
  command: string;
  /** True when the preview ended before the command did. */
  truncated: boolean;
}

const BASH_CALL = /^Bash\(([\s\S]*)$/;
// The command's JSON string, up to its closing quote or the end of a cut preview. A trailing lone
// backslash is left out, because it may be the start of an escape the cut removed.
const COMMAND_FIELD = /"command"\s*:\s*"((?:[^"\\]|\\[\s\S])*)/;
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

/**
 * The command of a `Bash(...)` permission preview, or null when the preview is not a Bash call
 * with a JSON input.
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
    const command = (parsed as Record<string, unknown>).command;
    if (typeof command !== "string") return null;
    return { command, truncated: false };
  } catch {
    // Not a whole JSON object: the preview was cut. Keep what the command field holds.
  }
  const field = COMMAND_FIELD.exec(body);
  return { command: field ? decodeJsonString(field[1]) : "", truncated: true };
}

/** The command's first non-empty line, shortened for a one-line summary. */
function firstLine(command: string): string {
  const line = command.split("\n").find((part) => part.trim() !== "") ?? "";
  const text = line.trim();
  return text.length > SUMMARY_LIMIT ? `${text.slice(0, SUMMARY_LIMIT - 1)}…` : text;
}

/**
 * A one-line description of what a collapsed approval row asks to run, e.g.
 * `Bash · git push origin release`. Null when the prompt is not a Bash call, so the caller keeps
 * its own wording.
 */
export function approvalActionSummary(elicitation: ElicitationRequest): string | null {
  const shell = bashCommandOf(elicitation.contentPreview);
  if (shell === null) return null;
  const summary = firstLine(shell.command);
  return summary ? `Bash · ${summary}` : "Bash";
}
