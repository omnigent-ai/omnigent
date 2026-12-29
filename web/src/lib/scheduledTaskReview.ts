// The review an automation change's approval card carries, read from the text the server's
// `_scheduled_task_review` writes after the policy's name: a request line, its permission and
// settings lines, then "Full automation instructions:", the instructions, and "Approve?".

import type { ScheduledTask } from "@/lib/scheduledTasksApi";

/** The policies that ask before an automation change; both write the same review. */
export const SCHEDULED_TASK_REVIEW_POLICIES: ReadonlySet<string> = new Set([
  "__ask_on_scheduled_task_change",
  "__check_scheduled_task_change",
]);

const INSTRUCTIONS_MARK = "\nFull automation instructions:\n";
const APPROVE_TAIL = "\nApprove?";
// The engine joins the reasons of several asking policies with "; ".
const JOINED_REASON = `${APPROVE_TAIL}; `;
const REQUEST_RE = /^Agent wants to (create|update) scheduled task (.+)\.$/;
const LEGACY_PREFIX = "Legacy partial update:";
const PERMISSION_PREFIX = "Task permission setting: ";
const SETTINGS_PREFIX = "Settings: ";
// A mode the update sets, with the notes the server may add after it.
const PERMISSION_RE =
  /^(agent default \(no task override\)|\S+)(?: \(skips approval prompts, so unattended runs act without asking\))?(?:; a continued session keeps its own permission mode)?$/;
// The server's cut for each setting's value.
const SETTING_VALUE_CHARS = 60;
// The settings the server writes first, in its order; it sorts the rest by key after them.
const SETTING_ORDER = [
  "name",
  "agent_id",
  "rrule",
  "trigger_config",
  "timezone",
  "state",
  "host_id",
  "workspace",
  "execution_target",
  "project_name",
  "project_id",
  "session_mode",
  "session_id",
  "permission_mode",
  "max_cost_usd",
  "max_retries",
  "overlap_mode",
  "model_override",
  "reasoning_effort",
  "workflow_id",
];
// Free text ahead of the compared settings, which could hold what reads as one of them.
const FREE_TEXT_SETTINGS: ReadonlySet<string> = new Set(["name", "trigger_config"]);
// The item the server writes in place of the settings it leaves out.
const SETTINGS_CUT = ", ...";
// Text the server writes in place of a prompt it will rewrite or that the request left out.
const NOT_STORED_AS_IS =
  /^(?:Runs (?:the|its) saved workflow\b.*The server writes the prompt that runs it,|\(unchanged; not supplied by legacy caller\)$)|\nSpecifics for each run of its saved workflow:\n/s;

export interface ScheduledTaskReview {
  action: "create" | "update";
  /** The task an update changes; null for a create, or an id the text leaves out or cuts. */
  taskId: string | null;
  /** The lines above the instructions: the request, its permission setting and its settings. */
  summary: string;
  instructions: string;
  /** Whether an update stores `instructions` as the task's prompt, so they diff against it. */
  storedAsIs: boolean;
}

/** The review in an automation change's card *message*, or null when it isn't one. */
export function scheduledTaskReviewOf(
  policyName: string,
  message: string,
): ScheduledTaskReview | null {
  // The policy engine writes each asking policy's reason after its name.
  const prefix = `${policyName}: `;
  if (
    !SCHEDULED_TASK_REVIEW_POLICIES.has(policyName) ||
    !message.startsWith(prefix) ||
    !message.endsWith(APPROVE_TAIL)
  ) {
    return null;
  }
  const review = message.slice(prefix.length);
  // Another policy's reason may follow, and these marks can't tell where this review ends.
  if (review.includes(JOINED_REASON)) return null;
  const mark = review.indexOf(INSTRUCTIONS_MARK);
  // A second mark means two policies' reviews joined, or instructions quoting the mark.
  if (mark < 0 || review.indexOf(INSTRUCTIONS_MARK, mark + 1) >= 0) return null;
  const summary = review.slice(0, mark);
  const request = REQUEST_RE.exec(summary.split("\n", 1)[0]!);
  if (!request) return null;
  const action = request[1] as "create" | "update";
  const subject = request[2]!;
  const instructions = review.slice(mark + INSTRUCTIONS_MARK.length, -APPROVE_TAIL.length);
  const update = action === "update";
  return {
    action,
    taskId: update && subject !== "(no id)" && !subject.endsWith("...") ? subject : null,
    summary,
    instructions,
    storedAsIs: update && !NOT_STORED_AS_IS.test(instructions),
  };
}

/** One setting an update changes, with its current and requested values as the card shows them. */
export interface ScheduledTaskSettingChange {
  label: string;
  from: string;
  to: string;
}

export interface ComparedSettings {
  changed: ScheduledTaskSettingChange[];
  /** Labels of the compared settings the update leaves as they are. */
  unchanged: string[];
}

/**
 * The permission mode, schedule, time zone and agent an update's *summary* changes on *task*.
 * A setting the text can't show for certain is left out of both lists.
 */
export function compareScheduledTaskSettings(
  summary: string,
  task: ScheduledTask,
): ComparedSettings {
  const changed: ScheduledTaskSettingChange[] = [];
  const unchanged: string[] = [];
  const lines = summary.split("\n");
  const permissionAt = lines[1]?.startsWith(LEGACY_PREFIX) ? 2 : 1;
  const settingsLine = lines.slice(permissionAt + 1).join("\n");
  // Free-text values could repeat these prefixes, and then neither line can be trusted.
  const repeated = [PERMISSION_PREFIX, SETTINGS_PREFIX].some(
    (prefix) => lines.filter((line) => line.startsWith(prefix)).length !== 1,
  );
  if (
    repeated ||
    !lines[permissionAt]?.startsWith(PERMISSION_PREFIX) ||
    !settingsLine.startsWith(SETTINGS_PREFIX)
  ) {
    return { changed, unchanged };
  }
  const compare = (label: string, requested: string | null | undefined, current: string) => {
    // A value the server cut can't tell a change past the cut from none.
    if (requested === null || requested?.endsWith("...")) return;
    if (requested === undefined || requested === current) unchanged.push(label);
    else changed.push({ label, from: current, to: requested });
  };
  compare(
    "Permission mode",
    requestedPermissionMode(lines[permissionAt]!.slice(PERMISSION_PREFIX.length)),
    task.permissionMode ?? "agent default",
  );
  const settings = requestedSettings(settingsLine.slice(SETTINGS_PREFIX.length));
  if (settings === null) return { changed, unchanged };
  // A trigger replaces the schedule in a way the settings line can't show as a value.
  if (!settings.has("trigger_config")) {
    compare("Schedule", settings.get("rrule"), settingText(task.rrule));
  }
  compare("Time zone", settings.get("timezone"), settingText(task.timezone));
  compare("Agent", settings.get("agent_id"), settingText(task.agentId));
  return { changed, unchanged };
}

/**
 * The mode a permission line requests: undefined when a legacy request leaves it as it is,
 * null when the text can't say for certain.
 */
function requestedPermissionMode(value: string): string | null | undefined {
  if (value === "unchanged (not supplied by legacy caller)") return undefined;
  const mode = PERMISSION_RE.exec(value)?.[1];
  if (mode === undefined) return null;
  return mode.startsWith("agent default") ? "agent default" : mode;
}

/**
 * Each setting on the *settings* line by key, null for one after free text that could hold it.
 * Null when the keys aren't in the order the server writes them, so some value holds a key.
 */
function requestedSettings(settings: string): Map<string, string | null> | null {
  const requested = new Map<string, string | null>();
  if (settings === "(none)") return requested;
  const line = settings.endsWith(SETTINGS_CUT) ? settings.slice(0, -SETTINGS_CUT.length) : settings;
  const matches = [...line.matchAll(/(?:^|, )([^\s=,]+)=/g)];
  if (matches[0]?.index !== 0) return null;
  let lastKnown = -1;
  let lastOther: string | null = null;
  let afterFreeText = false;
  for (const [index, match] of matches.entries()) {
    const key = match[1]!;
    const known = SETTING_ORDER.indexOf(key);
    const inOrder =
      known >= 0 ? lastOther === null && known > lastKnown : lastOther === null || key > lastOther;
    if (!inOrder) return null;
    if (known >= 0) lastKnown = known;
    else lastOther = key;
    const end = matches[index + 1]?.index ?? line.length;
    requested.set(key, afterFreeText ? null : line.slice(match.index + match[0].length, end));
    afterFreeText ||= FREE_TEXT_SETTINGS.has(key);
  }
  return requested;
}

/** A stored value as the settings line writes it: Python's text for it, cut to its length. */
function settingText(value: string | null): string {
  const text = value ?? "None";
  return text.length > SETTING_VALUE_CHARS ? `${text.slice(0, SETTING_VALUE_CHARS - 3)}...` : text;
}
