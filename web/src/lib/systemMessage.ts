// Detects and parses the `[System: ...]` user-role messages the runtime
// injects into conversations (task completion/failure/cancellation,
// timer firings, terminal-idle notifications, sub-agent wake notices).
// These are sent as
// role="user" because OpenAI-style chat formats lack a mid-conversation
// system-event role; the UI re-classifies them so they render as muted
// markers instead of normal user bubbles.

import type { MessageContentBlock } from "@/lib/blocks";
import { isTextBlock } from "@/lib/blocks";

const TEAMMATE_MESSAGE_RE =
  /^<teammate-message\s+[^>]*\bteammate_id="[^"]+"[^>]*>[\s\S]*?<\/teammate-message>/;
const AGENT_MESSAGE_RE = /^<agent-message\s+[^>]*\bfrom="[^"]+"[^>]*>[\s\S]*?<\/agent-message>/;
const TEAMMATE_MESSAGE_PREFIXES = [
  "Another Claude session sent a message:\n",
  "Another Claude session sent a message while you were working:\n",
  "A peer session sent a message while you were working:\n",
];
const TEAMMATE_DELIVERY_GUIDANCE = [
  "This came from another Claude session — not typed by your user,",
  'That "other Claude session" is an agent working inside this same session —',
];

/** Recognize older Claude task/team context that was persisted without is_meta. */
export function isClaudeAgentMessageContent(content: MessageContentBlock[]): boolean {
  if (content.some((block) => block.type !== "input_text")) return false;
  const texts = content.map((block) => ("text" in block ? block.text.trim() : "")).filter(Boolean);
  return texts.length > 0 && texts.every(isClaudeAgentMessageText);
}

function isClaudeAgentMessageText(text: string): boolean {
  if (isClaudeTaskNotificationText(text)) {
    return /<summary>\s*Agent\b/.test(text) || /<result>[\s\S]*<\/result>/.test(text);
  }
  const prefix = TEAMMATE_MESSAGE_PREFIXES.find((candidate) => text.startsWith(candidate));
  let remaining = prefix ? text.slice(prefix.length).trimStart() : text;
  let match = TEAMMATE_MESSAGE_RE.exec(remaining) ?? AGENT_MESSAGE_RE.exec(remaining);
  if (!match) return false;
  while (match) {
    remaining = remaining.slice(match[0].length).trimStart();
    if (!remaining) return true;
    match = TEAMMATE_MESSAGE_RE.exec(remaining) ?? AGENT_MESSAGE_RE.exec(remaining);
  }
  // Peer wrappers can append native delivery instructions after the envelopes.
  return Boolean(
    prefix && TEAMMATE_DELIVERY_GUIDANCE.some((guidance) => remaining.startsWith(guidance)),
  );
}

export type SystemMessageKind =
  | "task_completed"
  | "task_failed"
  | "task_cancelled"
  | "timer_fired"
  | "terminal_idle"
  | "session_resumed"
  | "subagent_wake"
  | "interrupted"
  | "system_reminder"
  | "tool_loaded"
  | "generic";

export interface ParsedSystemMessage {
  kind: SystemMessageKind;
  /** Human-readable label, no opaque ids. e.g. "Sub-agent completed". */
  label: string;
  /** Everything after the header line. Empty for headers without a body. */
  body: string;
}

const HEADER_RE = /^\[System: (.+)\]$/;
// Claude Code's own interrupt record (Escape), mirrored from its transcript.
// Not a `[System: ...]` marker, but we re-classify it the same way: a muted
// "Interrupted" indicator instead of a raw user bubble. Keep this exact so a
// user's bracketed question such as `[Request interrupted by user?]` still
// renders as normal text.
const INTERRUPT_RE = /^\[Request interrupted by user(?: for tool use)?\]$/;
const TASK_RE = /^task (\S+) \((tool|sub_agent|client_tool)\) (completed|failed|cancelled)$/;
const TIMER_RE = /^timer (\S+) fired$/;
const TERMINAL_RE = /^terminal (\S+) is idle$/;
const SUBAGENT_WAKE_RE =
  /^sub-agent .+ finished \((completed|failed|cancelled)\) — (?:\d+ )?results? waiting in inbox\. Call sys_read_inbox to collect\.$/;

// Claude Code's background-task wake, re-labelled by the client from the raw
// `<task-notification>` block the CLI injects (see `claudeTaskNotificationMarker`).
const BACKGROUND_TASK_RE = /^background task (\S+) (completed|failed|cancelled|finished)$/;
const TASK_NOTIFICATION_MARKERS = ["<task-notification>", "<task-id>", "</task-notification>"];

const TASK_KIND_LABEL: Record<string, string> = {
  tool: "Tool",
  sub_agent: "Sub-agent",
  client_tool: "Client tool",
};

// Standalone harness-injected `<system-reminder>` blocks and `Tool loaded.`
// notices arrive on role="user" in some native CLI transcripts. Match only when
// the entire message consists of those blocks/lines so user prompts that quote
// `<system-reminder>` or mention "Tool loaded." still render as normal bubbles.
// Cursor-anchored scanning guarantees O(n) runtime even on repeated unterminated
// opening tags by failing immediately on the first missing closing tag.
const SYSTEM_REMINDER_OPEN_RE = /^<system-reminder(?:\s+id="[^"<>\r\n]{1,240}")?>/;
const SYSTEM_REMINDER_CLOSE = "</system-reminder>";
const TOOL_LOADED_LINE_RE = /^Tool loaded(?:\.|: [A-Za-z_][\w.-]*\.?)$/;

function parseSystemReminderBlocks(text: string): ParsedSystemMessage | null {
  const trimmed = text.trim();
  if (!trimmed.startsWith("<system-reminder")) return null;
  const bodies: string[] = [];
  let count = 0;
  let cursor = 0;
  while (cursor < trimmed.length) {
    while (cursor < trimmed.length && /\s/.test(trimmed[cursor])) {
      cursor += 1;
    }
    if (cursor >= trimmed.length) break;
    // Opening tag with optional id attribute (<= 240 chars) fits well inside 300 chars.
    const openMatch = trimmed.slice(cursor, cursor + 300).match(SYSTEM_REMINDER_OPEN_RE);
    if (!openMatch) return null;
    const bodyStart = cursor + openMatch[0].length;
    const closeIdx = trimmed.indexOf(SYSTEM_REMINDER_CLOSE, bodyStart);
    if (closeIdx === -1) return null;
    count += 1;
    const inner = trimmed.slice(bodyStart, closeIdx).trim();
    if (inner.length > 0) bodies.push(inner);
    cursor = closeIdx + SYSTEM_REMINDER_CLOSE.length;
  }
  if (count === 0) return null;
  return {
    kind: "system_reminder",
    label: count === 1 ? "System reminder" : `${count} system reminders`,
    body: bodies.join("\n\n"),
  };
}

function parseToolLoadedLines(text: string): ParsedSystemMessage | null {
  const trimmed = text.trim();
  if (!trimmed.startsWith("Tool loaded")) return null;
  const lines = trimmed
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  if (lines.length === 0 || !lines.every((line) => TOOL_LOADED_LINE_RE.test(line))) {
    return null;
  }
  if (lines.length === 1) {
    return {
      kind: "tool_loaded",
      label: lines[0].replace(/\.$/, ""),
      body: "",
    };
  }
  return {
    kind: "tool_loaded",
    label: `${lines.length} tools loaded`,
    body: lines.join("\n"),
  };
}

export function parseSystemMessage(text: string): ParsedSystemMessage | null {
  const reminder = parseSystemReminderBlocks(text);
  if (reminder !== null) return reminder;

  const toolLoaded = parseToolLoadedLines(text);
  if (toolLoaded !== null) return toolLoaded;

  const newlineIdx = text.indexOf("\n");
  const firstLine = newlineIdx === -1 ? text : text.slice(0, newlineIdx);
  const body = newlineIdx === -1 ? "" : text.slice(newlineIdx + 1);

  if (firstLine === "[System: session resumed]") {
    return { kind: "session_resumed", label: "Session resumed", body };
  }

  if (INTERRUPT_RE.test(firstLine)) {
    return { kind: "interrupted", label: "Interrupted", body: "" };
  }

  const headerMatch = HEADER_RE.exec(firstLine);
  if (!headerMatch) return null;
  const inner = headerMatch[1];

  // The runner synthesizes `[System: interrupted]` for codex-native (which
  // writes no interrupt record of its own); render it the same as Claude's.
  if (inner === "interrupted") {
    return { kind: "interrupted", label: "Interrupted", body };
  }

  const taskMatch = TASK_RE.exec(inner);
  if (taskMatch) {
    const [, taskId, taskKind, status] = taskMatch;
    const kindLabel = TASK_KIND_LABEL[taskKind] ?? taskKind;
    if (status === "completed") {
      return {
        kind: "task_completed",
        label: `${kindLabel} ${taskId} completed`,
        body,
      };
    }
    if (status === "failed") {
      return {
        kind: "task_failed",
        label: `${kindLabel} ${taskId} failed`,
        body,
      };
    }
    return {
      kind: "task_cancelled",
      label: `${kindLabel} ${taskId} cancelled`,
      body: "",
    };
  }
  const backgroundMatch = BACKGROUND_TASK_RE.exec(inner);
  if (backgroundMatch) {
    const status = backgroundMatch[2] ?? "finished";
    const kind: SystemMessageKind =
      status === "completed"
        ? "task_completed"
        : status === "failed"
          ? "task_failed"
          : status === "cancelled"
            ? "task_cancelled"
            : "generic";
    return { kind, label: `Background task ${status}`, body };
  }
  const timerMatch = TIMER_RE.exec(inner);
  if (timerMatch) {
    return {
      kind: "timer_fired",
      label: `Timer ${timerMatch[1]} fired`,
      body,
    };
  }
  const terminalMatch = TERMINAL_RE.exec(inner);
  if (terminalMatch) {
    return {
      kind: "terminal_idle",
      label: `Terminal ${terminalMatch[1]} idle`,
      body: "",
    };
  }
  if (SUBAGENT_WAKE_RE.test(inner)) {
    return {
      kind: "subagent_wake",
      label: "Sub-agent result ready",
      body,
    };
  }
  // Known prefix, unknown pattern — still treat as a system marker so new
  // producers get the muted styling without an web change.
  return { kind: "generic", label: inner, body };
}

// Matches ChatPage's inline "[Attached: …]" marker stripper; the header check
// must see the same text extraction the bubble render uses.
const ATTACHED_RE = /\[Attached(?: file)?:\s*([^\]]*)\]\s*/g;

/** `text` without the "[Attached: …]" markers a native executor adds for uploads. */
export function withoutAttachedMarkers(text: string): string {
  return text.replace(ATTACHED_RE, "").trim();
}

/**
 * True when a user-role message is actually a runtime `[System: …]` marker
 * (task/timer/sub-agent notice, interrupt record) rather than a real user
 * turn. Shared by the transcript's turn derivation and the rail's eager
 * history loader so both agree on what counts as a rail tick — a mismatch
 * (loader counting markers the rail drops) can wedge the rail hidden.
 *
 * :param content: A user message block's content array.
 * :returns: ``true`` for a system marker, ``false`` for a real user message.
 */
export function isSystemUserContent(content: MessageContentBlock[]): boolean {
  const hasAttachments = content.some((c) => c.type === "input_image" || c.type === "input_file");
  if (hasAttachments) return false;
  const text = withoutAttachedMarkers(
    content
      .filter(isTextBlock)
      .map((c) => c.text)
      .join(""),
  );
  return parseSystemMessage(text) !== null;
}

/**
 * Whether ``text`` is the ``<task-notification>`` block Claude Code injects as
 * a user-role entry when a background task finishes.
 *
 * :param text: One user message text block.
 * :returns: ``true`` for a task notification, ``false`` otherwise.
 */
export function isClaudeTaskNotificationText(text: string): boolean {
  const trimmed = text.trim();
  return (
    /^<task-notification>[\s\S]*<\/task-notification>$/.test(trimmed) &&
    TASK_NOTIFICATION_MARKERS.every((marker) => trimmed.includes(marker))
  );
}

/**
 * Re-label a Claude Code ``<task-notification>`` block as a ``[System: …]``
 * marker. Claude resumes on the notification with no human message in
 * between; the marker keeps that resume visible as a turn boundary, so the
 * answer Claude had already finished is not folded into the follow-up work.
 *
 * :param text: One user message text block.
 * :returns: Marker text (header plus the notification's summary as the
 *   body), or ``null`` when ``text`` is not a task notification.
 */
export function claudeTaskNotificationMarker(text: string): string | null {
  if (!isClaudeTaskNotificationText(text)) return null;
  // The header regex takes the id as one token; an id with inner whitespace
  // would otherwise stop the marker parsing as a background task.
  const rawId = /<task-id>([^<]*)<\/task-id>/.exec(text)?.[1]?.trim() ?? "";
  const taskId = rawId !== "" && !/\s/.test(rawId) ? rawId : "unknown";
  const rawStatus = /<status>([^<]*)<\/status>/.exec(text)?.[1]?.trim().toLowerCase();
  const status =
    rawStatus === "completed" || rawStatus === "failed" || rawStatus === "cancelled"
      ? rawStatus
      : "finished";
  const summary = /<summary>([\s\S]*?)<\/summary>/.exec(text)?.[1]?.trim() ?? "";
  const header = `[System: background task ${taskId} ${status}]`;
  return summary ? `${header}\n${summary}` : header;
}

/**
 * System-marker content for a user message that is a Claude task notification.
 *
 * :param content: A user message block's content array.
 * :returns: One ``input_text`` block carrying the marker, or ``null`` for an
 *   ordinary user message.
 */
export function taskNotificationMarkerContent(
  content: MessageContentBlock[],
): MessageContentBlock[] | null {
  if (content.some((block) => !isTextBlock(block))) return null;
  if (isClaudeAgentMessageContent(content)) return null;
  if (content.some((block) => isTextBlock(block) && !isClaudeTaskNotificationText(block.text))) {
    return null;
  }
  for (const block of content) {
    if (!isTextBlock(block)) continue;
    const marker = claudeTaskNotificationMarker(block.text);
    if (marker !== null) return [{ type: "input_text", text: marker }];
  }
  return null;
}

// Must match UNATTENDED_RUN_NOTE in server/scheduled/fire.py. The browser contract
// uses the server's note to catch drift; unknown or modified notes stay visible.
export const AUTOMATION_CONTEXT_NOTE =
  "<omnigent-automation-context>\nNote: an Omnigent automation sent this message, and no one is watching this run. No one can answer questions, approve requests or give input, so work toward the goal above on your own. Don't ask questions, wait for confirmation or stop to request permission. When something is unclear, make a reasonable assumption only if it is easy to reverse and within the user's authorization. Record each assumption, its basis and how easily it can be changed. For decisions that are hard to reverse, involve significant trade-offs or would likely surprise the user, record the options and your recommendation, and defer the affected work. Continue independent work that does not depend on those decisions. If an action is denied or requires unavailable approval, skip that action and explain the blocker. Continue independent work and permitted alternatives. Do not change permission settings to get past the restriction. If you have the sys_journal tools, start by reading your journal with sys_journal_read; if the session has no plan, write one with sys_journal_write_plan (one step is fine); and before your final reply, write a status for each step you worked on with sys_journal_write_status. Lead your final reply with unresolved decisions and assumptions, prioritizing those the user is most likely to want to change, then summarize what you did and anything you couldn't do.\n</omnigent-automation-context>";

// Notes earlier servers sent, still at the end of the messages that carried them.
export const EARLIER_AUTOMATION_CONTEXT_NOTES: readonly string[] = [
  "<omnigent-automation-context>\nNote: an Omnigent automation sent this message, and no one is watching this run. No one can answer questions, approve requests or give input, so work toward the goal above on your own. Don't ask questions, wait for confirmation or stop to request permission. When something is unclear, make a reasonable assumption only if it is easy to reverse and within the user's authorization. Record each assumption, its basis and how easily it can be changed. For decisions that are hard to reverse, involve significant trade-offs or would likely surprise the user, record the options and your recommendation, and defer the affected work. Continue independent work that does not depend on those decisions. If an action is denied or requires unavailable approval, skip that action and explain the blocker. Continue independent work and permitted alternatives. Do not change permission settings to get past the restriction. Lead your final reply with unresolved decisions and assumptions, prioritizing those the user is most likely to want to change, then summarize what you did and anything you couldn't do.\n</omnigent-automation-context>",
];

const AUTOMATION_CONTEXT_OPEN = "<omnigent-automation-context>\n";

// The opening of a note that starts with its run time, as unattended_run_note sends it.
const AUTOMATION_CONTEXT_OPENING =
  /\n\n<omnigent-automation-context>\n(?:(?:Run time|Scheduled occurrence time): \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z \(Unix time \d+\)\.\n)?$/;

/** Hide only a canonical suffix; arbitrary text inside matching tags stays visible. */
export function stripAutomationContext(text: string): string {
  const trimmed = text.trimEnd();
  for (const note of [AUTOMATION_CONTEXT_NOTE, ...EARLIER_AUTOMATION_CONTEXT_NOTES]) {
    const body = note.slice(AUTOMATION_CONTEXT_OPEN.length);
    if (!trimmed.endsWith(body)) continue;
    const head = trimmed.slice(0, -body.length);
    const opening = AUTOMATION_CONTEXT_OPENING.exec(head);
    if (opening) return head.slice(0, -opening[0].length);
  }
  return text;
}
