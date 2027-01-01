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

// Openers of the CLAUDE.md, memory and session context Claude Code injects as
// `<system-reminder>` blocks; older hosts mirrored these requests as user rows.
const CLAUDE_INJECTED_CONTEXT_OPENERS = [
  "Codebase and user instructions are shown below.",
  "As you answer the user's questions, you can use the following context:",
  "These instruction files changed",
  "Instruction files were re-read",
  "Instructions no longer present:",
  "The session context has changed",
  "The session context was re-read",
];
// A nested CLAUDE.md or rules file Claude Code loads mid-turn.
const CLAUDE_CONTEXT_FILE_RE = /^Contents of [^\n]+\.md(?: \([^\n)]*\))?:\n/;
const SYSTEM_REMINDER_RE = /^<system-reminder>([\s\S]*?)<\/system-reminder>/;

/** Recognize a user row holding only Claude Code's injected instructions or session context. */
export function isClaudeInjectedContextContent(content: MessageContentBlock[]): boolean {
  if (content.some((block) => block.type !== "input_text")) return false;
  const texts = content.map((block) => ("text" in block ? block.text.trim() : "")).filter(Boolean);
  if (texts.length === 0) return false;
  let injected = false;
  for (const text of texts) {
    let remaining = text;
    while (remaining) {
      const match = SYSTEM_REMINDER_RE.exec(remaining);
      if (!match) return false;
      const body = (match[1] ?? "").trimStart();
      if (
        CLAUDE_INJECTED_CONTEXT_OPENERS.some((opener) => body.startsWith(opener)) ||
        CLAUDE_CONTEXT_FILE_RE.test(body)
      ) {
        injected = true;
      }
      remaining = remaining.slice(match[0].length).trimStart();
    }
  }
  return injected;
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
  | "reminder"
  | "generic";

export interface ParsedSystemMessage {
  kind: SystemMessageKind;
  /** Human-readable label, no opaque ids. e.g. "Sub-agent completed". */
  label: string;
  /** Everything after the header line. Empty for headers without a body. */
  body: string;
  /** Reminder fire time, epoch seconds in UTC. Set only for kind "reminder". */
  reminderAt?: number;
  /** The reminder's optional title. Set only for kind "reminder". */
  reminderTitle?: string;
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
// Reminders (omnigent/runner/tool_dispatch.py's sys_reminder_set) fire as
// role=user with their own header, not a `[System: ...]` one: the titled
// header carries the reminder's optional title, the legacy one matches what
// earlier servers sent. The fire time is whole-minute UTC, so it parses as a
// UTC date-time without a timezone guess.
const REMINDER_RE = /^\[Reminder set for (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC\]$/;
const TITLED_REMINDER_RE = /^\[Reminder: (.+) — set for (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC\]$/;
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

export function parseSystemMessage(text: string): ParsedSystemMessage | null {
  const newlineIdx = text.indexOf("\n");
  const firstLine = newlineIdx === -1 ? text : text.slice(0, newlineIdx);
  const body = newlineIdx === -1 ? "" : text.slice(newlineIdx + 1);

  if (firstLine === "[System: session resumed]") {
    return { kind: "session_resumed", label: "Session resumed", body };
  }

  if (INTERRUPT_RE.test(firstLine)) {
    return { kind: "interrupted", label: "Interrupted", body: "" };
  }

  const reminder = parseReminderHeader(text);
  if (reminder) return reminder;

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

/** Whole-minute UTC stamp in a reminder header, as epoch seconds. */
function reminderEpochSeconds(utcStamp: string): number {
  return Date.parse(`${utcStamp.replace(" ", "T")}:00Z`) / 1000;
}

/**
 * Parse a fired reminder's header, which (unlike the `[System: ...]` markers
 * above) carries no runtime metadata on the message to gate on — the header
 * text is the only provenance, so a user typing it exactly re-classifies too.
 * Both the titled header ``[Reminder: <title> — set for <time> UTC]`` and the
 * legacy untitled one parse; the title never holds ``]`` or a newline, which
 * ``reminder_title`` on the server strips.
 */
export function parseReminderHeader(text: string): ParsedSystemMessage | null {
  const newlineIdx = text.indexOf("\n");
  const firstLine = newlineIdx === -1 ? text : text.slice(0, newlineIdx);
  const body = newlineIdx === -1 ? "" : text.slice(newlineIdx + 1);
  const titledMatch = TITLED_REMINDER_RE.exec(firstLine);
  if (titledMatch) {
    return {
      kind: "reminder",
      label: "Reminder",
      body,
      reminderAt: reminderEpochSeconds(titledMatch[2] ?? ""),
      reminderTitle: titledMatch[1],
    };
  }
  const match = REMINDER_RE.exec(firstLine);
  if (match) {
    return {
      kind: "reminder",
      label: "Reminder",
      body,
      reminderAt: reminderEpochSeconds(match[1] ?? ""),
    };
  }
  return null;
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

// Mirrors _PASTED_CONTENT_RE in the claude-native bridge, which unwraps new rows.
const PASTED_CONTENT_RE =
  /<pasted_content id="[^"]*">([\s\S]*?)<\/pasted_content(?: id="[^"]*")?>/g;

/** `text` without the `<pasted_content>` wrappers Claude Code adds around pasted input. */
export function unwrapClaudePastedContent(text: string): string {
  if (!text.includes("<pasted_content")) return text;
  const unwrapped = text.replace(PASTED_CONTENT_RE, (_match, inner: string) =>
    inner.replace(/^\n/, "").replace(/\n$/, ""),
  );
  return unwrapped === text ? text : unwrapped.replace(/^\n+|\n+$/g, "");
}

// Must match UNATTENDED_RUN_NOTE in server/scheduled/fire.py. The browser contract
// uses the server's note to catch drift; unknown or modified notes stay visible.
export const AUTOMATION_CONTEXT_NOTE =
  "<omnigent-automation-context>\nNote: an Omnigent automation sent this message, and no one is watching this run. No one can answer questions, approve requests or give input, so work toward the goal above on your own. Don't ask questions, wait for confirmation or stop to request permission. When something is unclear, make a reasonable assumption only if it is easy to reverse and within the user's authorization. Record each assumption, its basis and how easily it can be changed. For decisions that are hard to reverse, involve significant trade-offs or would likely surprise the user, record the options and your recommendation, and defer the affected work. Continue independent work that does not depend on those decisions. If an action is denied or requires unavailable approval, skip that action and explain the blocker. Continue independent work and permitted alternatives. Do not change permission settings to get past the restriction. If you have the sys_journal tools, start by reading your journal with sys_journal_read; if the session has no plan, write one with sys_journal_write_plan (one step is fine); and before your final reply, write a status for each step you worked on with sys_journal_write_status. Lead your final reply with unresolved decisions and assumptions, prioritizing those the user is most likely to want to change, then summarize what you did and anything you couldn't do.\n</omnigent-automation-context>";

// Notes earlier servers sent, still at the end of the messages that carried them.
// The first is also what trigger checks are still sent (see fire.py).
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
